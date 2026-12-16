'use strict';
// Execute the actual shell protocol/composer functions in isolated Node VMs.
// Synthetic RPC/DOM only; this is not Android/WebView or provider acceptance.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {webcrypto} = require('node:crypto');
const source = fs.readFileSync(path.join(__dirname, '../android/app/src/main/assets/ui/app.js'), 'utf8').split(String.fromCharCode(13, 10)).join(String.fromCharCode(10));
function between(start, end) {
  const a = source.indexOf(start);
  const b = source.indexOf(end, a + start.length);
  assert.ok(a >= 0 && b > a, `missing production boundaries ${start} -> ${end}`);
  return source.slice(a, b);
}
function composer(rpc) {
  const file = {name: 'note.md', type: 'text/markdown', size: 4};
  const chat = {sid: 'sid-1', storedId: 'sid-1', running: true, runningRevision: 0,
    submissionToken: 0, activeSubmissionToken: 0, attachments: [file], queuedMessages: []};
  const ui = {input: {value: 'keep this', style: {}}};
  const calls = [];
  const removed = [];
  const errors = [];
  const pendingEnvelopes = [];
  const ctx = {chat, ui, console, sessionOpenGeneration: 0,
    atob: value => Buffer.from(value, 'base64').toString('binary'),
    window: {crypto: webcrypto},
    gw: {open: true, request: async (method, params) => {
      calls.push({method, params});
      if (method === 'attachment.preflight') {
        pendingEnvelopes.push(...(params.attachments || []));
        return {accepted: true, attachments: params.attachments || []};
      }
      const result = await rpc(method, params, ctx);
      if (method === 'file.attach' || method === 'image.attach_bytes' || method === 'pdf.attach') {
        const envelope = pendingEnvelopes.shift();
        assert.ok(envelope, `missing preflight envelope for ${method}`);
        return Object.assign({}, envelope, result || {});
      }
      return result;
    }},
    ensureSession: async () => chat.sid,
    fileToBase64: async f => ({base64: 'bm90ZQ==', dataUrl: 'data:text/markdown;base64,bm90ZQ=='}),
    renderAttachments() {}, autosize() {}, updateSendButton() {}, toast() {},
    addUser: value => ({remove: () => removed.push(value)}),
    addSystem() {}, addError: value => errors.push(value),
    saveQueuedMessages() {}, persistQueuedDraft() {},
    clearQueuedDraft: async () => ({cleared: true, cleanup_verified: true}),
    adoptJournalOwner(owner) {
      if (owner.journal_run_id != null || owner.run_id != null) {
        chat.journalRunId = owner.journal_run_id ?? owner.run_id;
      }
      if (owner.journal_mirror_token != null || owner.mirror_token != null) {
        chat.journalMirrorToken = owner.journal_mirror_token ?? owner.mirror_token;
      }
      if (owner.journal_execution_generation != null || owner.execution_generation != null) {
        chat.journalExecutionGeneration = owner.journal_execution_generation
          ?? owner.execution_generation;
      }
    },
    adoptPromptOwner(owner) {
      if (owner.run_id != null) chat.runId = owner.run_id;
      if (owner.mirror_token != null) chat.mirrorToken = owner.mirror_token;
      if (owner.execution_generation != null) chat.executionGeneration = owner.execution_generation;
    },
    adoptCompressionContinuation: async () => true,
    retireStream(id) { ctx.retired = id; if (chat.streamId === id) chat.streamId = null; },
    recoverSessionFromStream(id) { ctx.recovered = id; },
    setRunning(value) { chat.running = value; chat.runningRevision += 1; },
    openSession: async sid => { chat.sid = sid; chat.storedId = sid; return true; },
  };
  vm.createContext(ctx);
  const composerSource = [
    between('  async function attachmentEnvelope(', '  let status ='),
    between('  async function uploadAttachments(', '  function queueUncertainSubmission('),
    between('  function queueUncertainSubmission(', '  async function submit('),
    between('  async function submit(', '  function autosize()'),
  ].join(String.fromCharCode(10));
  vm.runInContext(composerSource + String.fromCharCode(10) + 'this.submit = submit;', ctx);
  return {ctx, chat, ui, calls, removed, errors, file};
}

function providerAuthHarness({streamId = null, retiredStreamId = null} = {}) {
  const chat = {sid: 'sid-1', storedId: 'sid-1', streamId,
    retiredStreamId, retiredStreamIds: new Set(retiredStreamId ? [retiredStreamId] : []),
    streamFenceGenerations: new Map()};
  const banners = [], listeners = [];
  const ctx = {chat, console, banners, gw: {eventListeners: {add: f => listeners.push(f)}},
    showSetupBanner: (...args) => banners.push(args)};
  vm.createContext(ctx);
  vm.runInContext(['let providerAuthRequired = false;',
    between('  const GLOBAL_EVENTS = new Set(', '  async function recoverSessionFromStream('),
    between('  gw.eventListeners.add(ev => {', '  // ───────────────────────────── server → client questions')].join('\n'), ctx);
  return {emit: event => listeners[0](event), banners};
}

test('provider.auth fences stale owners while preserving ownerless primary/auxiliary behavior', () => {
  const h = providerAuthHarness({streamId: 'active', retiredStreamId: 'retired'});
  assert.equal(h.emit({type: 'provider.auth', session_id: 'other', payload: {setup_required: true}}), false);
  assert.equal(h.emit({type: 'provider.auth', session_id: 'sid-1', stream_id: 'retired', payload: {setup_required: true}}), false);
  assert.equal(h.banners.length, 0);
  assert.equal(h.emit({type: 'provider.auth', payload: {setup_required: true}}), true);
  assert.equal(h.banners.length, 1);
  assert.equal(h.emit({type: 'provider.auth', payload: {setup_required: true, suppressed: true}}), true);
  assert.equal(h.banners.length, 1);
});

test('uncertain active steer keeps running and the exact text/file draft, with no automatic resend', async () => {
  const h = composer(async method => {
    if (method === 'file.attach') return {path: '/ws/note.md', ref_text: 'file: /ws/note.md'};
    const e = new Error('gateway_steer_uncertain');
    e.data = {active_stream_id: 'stream-1', delivery_uncertain: true};
    throw e;
  });
  await h.ctx.submit();
  assert.equal(h.chat.running, true);
  assert.equal(h.ui.input.value, 'keep this');
  assert.deepEqual(h.chat.attachments, [h.file]);
  assert.deepEqual(h.calls.map(c => c.method), ['attachment.preflight', 'file.attach', 'prompt.submit']);
  assert.equal(h.chat.queuedMessages.length, 1);
  assert.equal(h.chat.queuedMessages[0].delivery_uncertain, true);
  assert.ok(h.chat.queuedMessages[0].operation_token);
  await h.ctx.submit();
  assert.equal(h.calls.filter(c => c.method === 'prompt.submit').length, 1);
  assert.equal(h.removed.length, 1);
  assert.match(h.errors[0], /尚未确认|未确认/);
});

test('successful submission uploads captured files and preserves edits/new files made while awaiting admission', async () => {
  const newer = {name: 'later.md', type: 'text/markdown', size: 2};
  const h = composer(async (method, _params, ctx) => {
    if (method === 'file.attach') return {path: '/ws/note.md', ref_text: 'file: /ws/note.md'};
    ctx.ui.input.value = 'typed later';
    ctx.chat.attachments.push(newer);
    return {status: 'streaming', stream_id: 'stream-2'};
  });
  await h.ctx.submit();
  assert.deepEqual(h.calls.map(c => c.method), ['attachment.preflight', 'file.attach', 'prompt.submit']);
  assert.equal(h.calls[2].params.attachments[0].path, '/ws/note.md');
  assert.equal(h.ui.input.value, 'typed later');
  assert.deepEqual(h.chat.attachments, [newer]);
});

test('uncertain attachment submission preserves the uploaded turn for an exact retry', async () => {
  let attempts = 0;
  const h = composer(async (method) => {
    if (method === 'file.attach') return {
      path: '/ws/note.md', ref_text: 'file: /ws/note.md', upload_id: 'upload-1',
    };
    attempts += 1;
    if (attempts === 1) {
      const error = new Error('response lost after admission');
      error.data = {delivery_uncertain: true, active_stream_id: 'stream-1'};
      throw error;
    }
    return {status: 'streaming', stream_id: 'stream-retry'};
  });
  await h.ctx.submit();
  const item = h.chat.queuedMessages[0];
  assert.equal(item.delivery_uncertain, true);
  assert.equal(item.submitted_text, 'keep this\n\nfile: /ws/note.md');
  assert.equal(item.attachments[0].upload_id, 'upload-1');

  item.delivery_uncertain = false;
  h.chat.running = false;
  await h.ctx.submit(item.text, {queueItem: item});
  const submissions = h.calls.filter(call => call.method === 'prompt.submit');
  assert.equal(submissions.length, 2);
  assert.equal(submissions[1].params.text, 'keep this\n\nfile: /ws/note.md');
  assert.equal(submissions[1].params.attachments[0].upload_id, 'upload-1');
  assert.equal(h.calls.filter(call => call.method === 'file.attach').length, 1);
});

test('uncertain attachment-only submission preserves exact uploaded text and references', async () => {
  const h = composer(async method => {
    if (method === 'file.attach') return {
      path: '/ws/image.png', ref_text: '附件路径：/ws/image.png', upload_id: 'upload-only',
    };
    const error = new Error('response lost after attachment admission');
    error.data = {delivery_uncertain: true, active_stream_id: 'stream-only'};
    throw error;
  });
  h.ui.input.value = '';
  await h.ctx.submit();
  const item = h.chat.queuedMessages[0];
  assert.ok(item);
  assert.equal(item.text, '附件路径：/ws/image.png');
  assert.equal(item.submitted_text, '附件路径：/ws/image.png');
  assert.equal(item.attachments[0].upload_id, 'upload-only');
  assert.equal(item.delivery_uncertain, true);
});

test('successful admission retains the complete owner tuple for later prompts', async () => {
  const h = composer(async (method, params) => method === 'file.attach'
    ? {path: '/ws/note.md', ref_text: 'file: /ws/note.md'}
    : {status: 'streaming', stream_id: 'stream-owner', operation_token: params.operation_token,
      run_id: 'run-owner', mirror_token: 'mirror-owner', execution_generation: 'generation-owner'});
  await h.ctx.submit();
  assert.equal(h.chat.streamId, 'stream-owner');
  assert.equal(h.chat.runId, null);
  assert.equal(h.chat.journalRunId, 'run-owner');
  assert.equal(h.chat.journalMirrorToken, 'mirror-owner');
  assert.equal(h.chat.journalExecutionGeneration, 'generation-owner');
});

test('submission adopts a compressed continuation before admission', async () => {
  const h = composer(async method => {
    if (method === 'file.attach') return {path: '/ws/note.md'};
    return {status: 'streaming', stream_id: 'stream-next'};
  });
  let called = 0;
  h.ctx.adoptCompressionContinuation = async queueItem => {
    called += 1;
    assert.equal(queueItem, null);
    return true;
  };
  await h.ctx.submit();
  assert.equal(called, 1);
});

function continuationComposer(rpc) {
  const f = composer(async (method, params, ctx) => method === 'session.resume'
    ? {session_id: 'sid-next', messages: [], running: false, active_stream_id: null}
    : rpc(method, params, ctx));
  const visible = [];
  f.chat.running = false;
  f.chat.attachments = [];
  f.chat.compressionContinuationId = 'sid-next';
  Object.assign(f.ctx, {
    asks: new Map(),
    adoptSnapshot(result) { f.chat.sid = result.session_id; f.chat.storedId = result.session_id; },
    renderHistory() { visible.length = 0; }, appendText() {}, appendReasoning() {}, textOf: x => x,
    addUser(value) {
      const row = {value, remove() { const i = visible.indexOf(row); if (i >= 0) visible.splice(i, 1); }};
      visible.push(row);
      return row;
    },
  });
  f.ctx.gw.received = new Map();
  vm.runInContext(between('  async function ensureSession(', '  const queuedDraftSaves ='), f.ctx);
  return {...f, visible};
}

test('an owned continuation registration failure restores idle state and displays its error', async () => {
  const f = continuationComposer(async () => { throw new Error('must not submit'); });
  f.ctx.bridge = {};
  f.ctx.native = async () => '';
  assert.equal(await f.ctx.submit(), false);
  assert.equal(f.chat.sid, 'sid-next');
  assert.equal(f.chat.running, false);
  assert.equal(f.chat.submitting, false);
  assert.equal(f.errors.length, 1);
  assert.equal(f.ui.input.value, 'keep this');
});

test('the submitted user bubble belongs to the adopted compression continuation transcript', async () => {
  const f = continuationComposer(async method => method === 'session.draft.clear'
    ? {cleared: true, cleanup_verified: true}
    : {status: 'streaming', stream_id: 'next-stream'});
  assert.equal(await f.ctx.submit(), true);
  assert.deepEqual(f.visible.map(row => row.value), ['keep this']);
  assert.equal(f.calls.at(-1).params.session_id, 'sid-next');
  assert.equal(f.ui.input.value, '');
});

test('automatic queued turns never borrow or remove unsent composer attachments', async () => {
  const f = composer(async method => method === 'file.attach'
    ? {path: '/ws/private-draft.md', ref_text: 'file: /ws/private-draft.md'}
    : {status: 'streaming', stream_id: 'queued-stream'});
  Object.assign(f.chat, {running: false, queuedMessages: [{session_id: 'sid-1', text: 'queued goal'}], queueDraining: false});
  Object.assign(f.ctx, {saveQueuedMessages() {}, persistQueuedDraft() {}});
  vm.runInContext(between('  function queueNextTurn(', '  function newChat('), f.ctx);
  await f.ctx.drainQueuedMessages();
  assert.deepEqual(f.calls.map(call => call.method), ['prompt.submit']);
  assert.equal(f.calls[0].params.attachments, undefined);
  assert.deepEqual(f.chat.attachments, [f.file]);
  assert.equal(f.ui.input.value, 'keep this');
});

test('a completion while submission is pending wins over its later failure', async () => {
  const h = composer(async (method, _params, ctx) => {
    if (method === 'file.attach') return {path: '/ws/note.md'};
    ctx.setRunning(false);
    const e = new Error('uncertain');
    e.data = {active_stream_id: 'stream-1', delivery_uncertain: true};
    throw e;
  });
  await h.ctx.submit();
  assert.equal(h.chat.running, false);
  assert.equal(h.ui.input.value, 'keep this');
  assert.deepEqual(h.chat.attachments, [h.file]);
});

test('a delayed interrupt outcome cannot change a different session or a newer turn', async () => {
  for (const outcome of ['cancelled', 'no_active_stream', 'uncertain', 'transport_failure']) {
    let resolve, reject;
    const h = composer(() => new Promise((yes, no) => { resolve = yes; reject = no; }));
    h.ui.input.value = '';
    h.chat.attachments = [];
    h.chat.streamId = 'stream-a';
    const stopping = h.ctx.submit();
    h.chat.sid = 'session-b';
    h.chat.storedId = 'session-b';
    h.chat.streamId = 'stream-b';
    h.chat.runningRevision += 1;
    h.ctx.sessionOpenGeneration += 1;
    if (outcome === 'transport_failure') {
      const error = new Error('lost response');
      error.data = {delivery_uncertain: true};
      reject(error);
    } else {
      resolve(outcome === 'cancelled' ? {cancelled: true, stream_id: 'stream-a'}
        : outcome === 'uncertain' ? {delivery_uncertain: true, stream_id: 'stream-a'}
        : {status: 'no_active_stream'});
    }
    await stopping;
    assert.equal(h.chat.running, true, outcome);
    assert.equal(h.chat.streamId, 'stream-b', outcome);
    assert.equal(h.ctx.retired, undefined, outcome);
    assert.equal(h.ctx.recovered, undefined, outcome);
    assert.deepEqual(h.errors, [], outcome);
  }
});

test('session rotation opens the continuation but retains the draft without resending', async () => {
  const h = composer(async method => {
    if (method === 'file.attach') return {path: '/ws/note.md'};
    const e = new Error('session rotated');
    e.data = {code: 'session_rotated', continuation_session_id: 'next-sid'};
    throw e;
  });
  await h.ctx.submit();
  assert.equal(h.chat.sid, 'next-sid');
  assert.equal(h.ui.input.value, 'keep this');
  assert.deepEqual(h.chat.attachments, [h.file]);
  assert.equal(h.calls.filter(c => c.method === 'prompt.submit').length, 1);
});

test('queued continuation remains attached after session rotation instead of being dropped', async () => {
  const start = source.indexOf('  function queueNextTurn(');
  const end = source.indexOf('  function newChat(', start);
  assert.ok(start >= 0 && end > start);
  const item = {session_id: 'sid-old', text: 'continue', goal_continuation_id: 'goal-1'};
  const ctx = {
    chat: {sid: 'sid-old', storedId: 'sid-old', running: false, submitting: false,
      queueDraining: false, queuedMessages: [item]},
    submit: async (_text, options) => {
      assert.equal(options.goal_continuation_id, 'goal-1');
      assert.equal(options.queueItem, item);
      ctx.chat.sid = 'sid-new';
      ctx.chat.storedId = 'sid-new';
      options.queueItem.session_id = 'sid-new';
      return false;
    },
    persistQueuedMessages() {}, persistQueuedDraft() {}, saveQueuedMessages() {},
  };
  vm.createContext(ctx);
  vm.runInContext(source.slice(start, end) + '\nthis.drainQueuedMessages = drainQueuedMessages;', ctx);
  await ctx.drainQueuedMessages();
  assert.deepEqual(ctx.chat.queuedMessages, [item]);
  assert.equal(item.session_id, 'sid-new');
});

test('returning to a session drains its queue even when another session is first', async () => {
  const start = source.indexOf('  function queueNextTurn(');
  const end = source.indexOf('  function newChat(', start);
  assert.ok(start >= 0 && end > start);
  const other = {session_id: 'sid-b', text: 'B', goal_continuation_id: ''};
  const current = {session_id: 'sid-a', text: 'A', goal_continuation_id: 'goal-a'};
  const sent = [];
  const ctx = {
    chat: {sid: 'sid-a', storedId: 'sid-a', running: false, submitting: false,
      queueDraining: false, queuedMessages: [other, current]},
    submit: async (text, options) => {
      sent.push({text, options});
      return true;
    },
    persistQueuedMessages() {}, persistQueuedDraft() {}, saveQueuedMessages() {},
  };
  vm.createContext(ctx);
  vm.runInContext(source.slice(start, end) + '\nthis.drainQueuedMessages = drainQueuedMessages;', ctx);
  await ctx.drainQueuedMessages();
  assert.deepEqual(sent.map(x => x.text), ['A']);
  assert.deepEqual(ctx.chat.queuedMessages, [other]);
});

test('completion during an awaited queue submission schedules the next idle drain', async () => {
  const sent = [], timers = [];
  const ctx = {
    chat: {sid: 'sid-a', storedId: 'sid-a', running: false, submitting: false,
      queueDraining: false, queuedMessages: [
        {session_id: 'sid-a', text: 'first'}, {session_id: 'sid-a', text: 'second'},
      ]},
    async submit(text) {
      sent.push(text);
      ctx.chat.running = false;
      await ctx.drainQueuedMessages(); // onComplete while native/admission is awaited.
      return true;
    },
    persistQueuedDraft() {}, saveQueuedMessages() {},
    setTimeout(callback) { timers.push(callback); return timers.length; },
  };
  vm.createContext(ctx);
  vm.runInContext(between('  function queueNextTurn(', '  function newChat(')
    + '\nthis.drainQueuedMessages = drainQueuedMessages;', ctx);
  await ctx.drainQueuedMessages();
  assert.equal(timers.length, 1);
  while (timers.length) await timers.shift()();
  assert.deepEqual(sent, ['first', 'second']);
  assert.equal(ctx.chat.queuedMessages.length, 0);
});

test('uncertain queued admission is not automatically replayed after completion', async () => {
  const sent = [];
  const messages = [];
  const ctx = {
    chat: {sid: 'sid-a', storedId: 'sid-a', running: false, submitting: false,
      queueDraining: false, queuedMessages: [{
        session_id: 'sid-a', text: 'may already run', goal_continuation_id: '',
        operation_token: 'ui-op-1', delivery_uncertain: true,
      }]},
    submit: async text => { sent.push(text); return true; },
    addSystem: text => messages.push(text),
    persistQueuedDraft() {}, saveQueuedMessages() {},
  };
  vm.createContext(ctx);
  vm.runInContext(between('  function queueNextTurn(', '  function newChat(')
    + '\nthis.drainQueuedMessages = drainQueuedMessages;', ctx);
  await ctx.drainQueuedMessages();
  assert.deepEqual(sent, []);
  assert.match(messages[0], /尚未确认|暂停自动重发/);
});

test('a recovered queued admission remains durably queued until confirmation', async () => {
  const item = {session_id: 'sid-1', text: 'may already run', goal_continuation_id: '',
    operation_token: 'ui-op-2'};
  const f = composer(async method => method === 'prompt.submit'
    ? {status: 'streaming', stream_id: 'stream-2', recovered: true}
    : {status: 'streaming', stream_id: 'unused'});
  f.chat.running = false;
  f.chat.attachments = [];
  f.chat.queuedMessages = [item];
  f.chat.queueDraining = false;
  const saved = [];
  const drafts = [];
  const messages = [];
  Object.assign(f.ctx, {
    saveQueuedMessages(rows) { saved.push(JSON.parse(JSON.stringify(rows))); },
    persistQueuedDraft(sessionId, row) { drafts.push({sessionId, row}); },
    addSystem(text) { messages.push(text); },
  });
  vm.runInContext(between('  function queueNextTurn(', '  function newChat(')
    + '\nthis.drainQueuedMessages = drainQueuedMessages;', f.ctx);
  assert.equal(await f.ctx.drainQueuedMessages(), undefined);
  assert.deepEqual(f.chat.queuedMessages, [item]);
  assert.equal(item.delivery_uncertain, true);
  assert.equal(saved.at(-1)[0].operation_token, 'ui-op-2');
  assert.equal(drafts.at(-1).row, item);
  assert.match(messages[0], /失去确认|尚未确认|未确认/);
});

test('an invalidated failed drain preserves a newer session queue wake without resending the failed item', async () => {
  let release;
  const sent = [], timers = [];
  const ctx = {
    chat: {sid: 'sid-a', storedId: 'sid-a', running: false, submitting: false, queueDraining: false,
      queuedMessages: [{session_id: 'sid-a', text: 'A'}, {session_id: 'sid-b', text: 'B'}]},
    submit(text) { sent.push(text); return text === 'A' ? new Promise(resolve => { release = resolve; }) : Promise.resolve(true); },
    saveQueuedMessages() {}, persistQueuedDraft() {},
    setTimeout(callback) { timers.push(callback); return timers.length; },
  };
  vm.createContext(ctx);
  vm.runInContext(between('  function queueNextTurn(', '  function newChat('), ctx);
  const first = ctx.drainQueuedMessages();
  ctx.chat.sid = 'sid-b';
  ctx.chat.storedId = 'sid-b';
  await ctx.drainQueuedMessages();
  release(false);
  await first;
  assert.equal(timers.length, 1);
  while (timers.length) await timers.shift()();
  assert.deepEqual(sent, ['A', 'B']);
  assert.deepEqual(ctx.chat.queuedMessages.map(row => row.text), ['A']);
});

test('session resume restores a server-persisted goal continuation into the queue', () => {
  const start = source.indexOf('  function restoreQueuedDraft(');
  const end = source.indexOf('  function queueNextTurn(', start);
  assert.ok(start >= 0 && end > start);
  const ctx = {
    chat: {queuedMessages: []},
    saveQueuedMessages() {},
    addSystem() {},
  };
  vm.createContext(ctx);
  vm.runInContext(source.slice(start, end) + '\nthis.restoreQueuedDraft = restoreQueuedDraft;', ctx);
  ctx.restoreQueuedDraft({composer_draft: {
    text: 'continue the goal', goal_continuation_id: 'goal-1', operation_token: 'ui-token-1',
  }}, 'sid-a');
  assert.equal(JSON.stringify(ctx.chat.queuedMessages), JSON.stringify([{
    session_id: 'sid-a', text: 'continue the goal', submitted_text: 'continue the goal',
    attachments: [], goal_continuation_id: 'goal-1', operation_token: 'ui-token-1',
    delivery_uncertain: true,
  }]));
});

test('session resume replaces a stale local operation token with the server draft token', () => {
  const start = source.indexOf('  function restoreQueuedDraft(');
  const end = source.indexOf('  function queueNextTurn(', start);
  const saved = [];
  const ctx = {
    chat: {queuedMessages: [{session_id: 'sid-a', text: 'continue the goal', submitted_text: 'continue the goal',
      attachments: [], goal_continuation_id: 'goal-1', operation_token: 'ui-old', delivery_uncertain: false}]},
    saveQueuedMessages(rows) { saved.push(rows); },
    addSystem() {},
  };
  vm.createContext(ctx);
  vm.runInContext(source.slice(start, end) + '\nthis.restoreQueuedDraft = restoreQueuedDraft;', ctx);
  ctx.restoreQueuedDraft({composer_draft: {
    text: 'continue the goal', goal_continuation_id: 'goal-1', operation_token: 'ui-new',
  }}, 'sid-a');
  assert.equal(ctx.chat.queuedMessages.length, 2);
  assert.equal(ctx.chat.queuedMessages[0].operation_token, 'ui-old');
  assert.equal(ctx.chat.queuedMessages[0].delivery_uncertain, false);
  assert.equal(ctx.chat.queuedMessages[1].operation_token, 'ui-new');
  assert.equal(ctx.chat.queuedMessages[1].delivery_uncertain, true);
  assert.equal(saved.length, 1);
});

function completionFixture() {
  const turn = {
    wrap: {appendChild() {}, querySelector() { return null; }},
    seg: null, segText: '', allText: ['done'], reason: null, reasonText: '',
    statusEl: null, completed: false, completionPayload: null,
  };
  const rendered = [];
  const ctx = {
    chat: {turn, streamId: 'stream-1'},
    providerAuthRequired: false,
    beginTurn: () => ctx.chat.turn,
    clearStatus() {}, sealSegment() {}, appendText() {}, appendReasoning() {},
    textOf: value => String(value || ''),
    el: () => {
      const node = {style: {}, childNodes: [], appendChild() {}, textContent: '', onclick: null};
      rendered.push(node);
      return node;
    },
    showSetupBanner() {},
    copy() {}, bridge: null, scrollToBottom() {},
    retireStream(id) { ctx.retired = id; ctx.chat.streamId = null; },
    setRunning(value) { ctx.running = value; },
    drainQueuedMessages() { ctx.drained = (ctx.drained || 0) + 1; },
  };
  vm.createContext(ctx);
  const start = source.indexOf('  function onComplete(');
  const end = source.indexOf('  // Rebuild a transcript', start);
  assert.ok(start >= 0 && end > start);
  vm.runInContext(source.slice(start, end) + '\nthis.onComplete = onComplete;', ctx);
  ctx.rendered = rendered;
  return ctx;
}

test('done renders completion content but waits for stream_end before retiring the stream', () => {
  const ctx = completionFixture();
  ctx.onComplete({text: 'done', status: 'complete'});
  assert.equal(ctx.retired, undefined);
  assert.equal(ctx.drained, undefined);
  assert.equal(ctx.chat.turn.completed, true);
  ctx.onComplete({status: 'complete', stream_end: true});
  assert.equal(ctx.retired, 'stream-1');
  assert.equal(ctx.running, false);
  assert.equal(ctx.drained, 1);
});

test('a confirmed cancelled completion is terminal even without a separate stream_end event', () => {
  const ctx = completionFixture();
  ctx.onComplete({status: 'interrupted', cancelled: true, stream_id: 'stream-1'});
  assert.equal(ctx.retired, 'stream-1');
  assert.equal(ctx.chat.streamId, null);
  assert.equal(ctx.running, false);
  assert.equal(ctx.drained, 1);
});

test('setup-required completion renders the sanitized provider auth message', () => {
  const ctx = completionFixture();
  const message = '服务商认证失败（HTTP 401），已停止重试。';
  ctx.onComplete({status: 'error', terminal: true, setup_required: true, message});
  assert.ok(ctx.rendered.some(node => node.textContent === '⚠ ' + message));
});

function sessionsFixture(snapshot) {
  const h = gateway();
  const chat = {sid: 'sid-1', storedId: 'sid-1', streamId: 'stream-1', running: true, runningRevision: 0,
    compressionContinuationId: null, queuedMessages: []};
  h.gw.resetStream('stream-1', 'stream-1:5');
  const renders = [], text = [], reasoning = [], tools = [], calls = [];
  h.gw.request = async (method, params) => { calls.push({method, params}); return snapshot; };
  const ctx = {chat, gw: h.gw, sessionOpenGeneration: 0, asks: new Map(),
    sessionResumeOwner(r) {
      const snapshot = r.runtime_journal_snapshot || {};
      const sources = [r, r.runtime_journal, snapshot, snapshot.identity,
        snapshot.anchor_activity_scene && snapshot.anchor_activity_scene.identity];
      const first = (...keys) => {
        for (const source of sources) {
          if (!source || typeof source !== 'object') continue;
          for (const key of keys) if (source[key] != null && String(source[key]) !== '') return source[key];
        }
        return null;
      };
      return {
        session_id: r.session_id,
        stream_id: r.active_stream_id || first('stream_id', 'streamId'),
        journal_run_id: first('run_id', 'runId'), journal_mirror_token: first('mirror_token', 'mirrorToken'),
        journal_execution_generation: first('execution_generation', 'generation'),
      };
    },
    adoptJournalOwner(owner) {
      if (owner.stream_id && !chat.streamId) chat.streamId = owner.stream_id;
      if (owner.journal_run_id != null) chat.journalRunId = owner.journal_run_id;
      if (owner.journal_mirror_token != null) chat.journalMirrorToken = owner.journal_mirror_token;
      if (owner.journal_execution_generation != null) {
        chat.journalExecutionGeneration = owner.journal_execution_generation;
      }
    },
    adoptSnapshot(r) { chat.sid = r.session_id; chat.storedId = r.session_id; },
    renderHistory(messages) { renders.push(messages); },
    addUser() {}, appendText(value) { text.push(value); }, appendReasoning(value) { reasoning.push(value); },
    onToolStart(value) { tools.push({type: 'start', value}); },
    onToolComplete(value) { tools.push({type: 'complete', value}); },
    setRunning(value) { chat.running = value; }, textOf: x => x, toast() {},
  };
  vm.createContext(ctx);
  vm.runInContext(between('  async function openSession(', '  function newChat(') + '\nthis.openSession = openSession;', ctx);
  return {h, ctx, chat, renders, text, reasoning, tools, calls};
}

function recoveryFixture() {
  const start = source.indexOf('  let recoverySerial = 0;');
  const end = source.indexOf('  gw.eventListeners.add(ev => {', start);
  assert.ok(start >= 0 && end > start);
  const calls = [];
  const timers = [];
  let resolveFirst;
  const chat = {storedId: 'sid-1', streamId: 'stream-old', retiredStreamId: null,
    executionGeneration: 7};
  const ctx = {
    chat,
    gw: {open: true},
    addSystem() {}, addError() {},
    retireStream(streamId) {
      chat.retiredStreamId = streamId;
      if (chat.streamId === streamId) chat.streamId = null;
      chat.executionGeneration = null;
    },
    openSession: async (...args) => {
      calls.push(args);
      if (calls.length === 1) return new Promise(resolve => { resolveFirst = resolve; });
      return true;
    },
    setTimeout(callback) {
      timers.push(callback);
      return timers.length;
    },
  };
  vm.createContext(ctx);
  vm.runInContext(source.slice(start, end)
    + '\nthis.recoverSessionFromStream = recoverSessionFromStream;', ctx);
  return {
    ctx, calls, timers,
    resolveFirst() { resolveFirst(true); },
  };
}

test('queued stream recovery retries a newer stream after the older recovery completes', async () => {
  const f = recoveryFixture();
  const first = f.ctx.recoverSessionFromStream('stream-old');
  assert.equal(f.calls.length, 1);
  await f.ctx.recoverSessionFromStream('stream-new');
  f.resolveFirst();
  await first;
  assert.equal(f.timers.length, 1);
  await f.timers.shift()();
  assert.deepEqual(f.calls.map(args => args[2]), ['stream-old', 'stream-new']);
});

test('queued newer recovery fences every older stream frame and prompt until replacement installs', async () => {
  const f = fencedRecoveryFixture();
  f.chat.streamId = 'stream-a';
  f.chat.retiredStreamId = null;
  let resolveResume;
  const timers = [];
  f.ctx.setTimeout = callback => { timers.push(callback); return timers.length; };
  f.gw.request = () => new Promise(resolve => { resolveResume = resolve; });
  const first = f.ctx.recoverSessionFromStream('stream-a');
  await Promise.resolve();
  await f.ctx.recoverSessionFromStream('stream-b');

  assert.equal(f.listener({type: 'message.delta', session_id: 'sid-1', stream_id: 'stream-a',
    payload: {text: 'late A'}}), false);
  assert.deepEqual(f.appended, []);
  f.gw.requestHandler({id: 'old-a-prompt', method: 'approval', params: {
    session_id: 'sid-1', stream_id: 'stream-a', execution_generation: 7,
  }});
  assert.equal(f.approvals, 0);
  assert.equal(f.failed.at(-1)[0], 'old-a-prompt');
  assert.equal(f.chat.streamId, null);

  resolveResume({session_id: 'sid-1', active_stream_id: null, messages: [], running: false});
  await first;
});

function fencedRecoveryFixture() {
  const eventStart = source.indexOf('  const GLOBAL_EVENTS =');
  const eventEnd = source.indexOf('  // ───────────────────────────── server → client questions', eventStart);
  const promptStart = source.indexOf('  function ownerValue(');
  const promptEnd = source.indexOf('  // ───────────────────────────── sessions', promptStart);
  const sessionStart = source.indexOf('  let sessionOpenGeneration = 0;');
  const sessionEnd = source.indexOf('  const queuedDraftSaves =', sessionStart);
  assert.ok(eventStart >= 0 && eventEnd > eventStart);
  assert.ok(promptStart >= 0 && promptEnd > promptStart);
  assert.ok(sessionStart >= 0 && sessionEnd > sessionStart);
  const failed = [];
  const appended = [];
  const statuses = [];
  let approvals = 0;
  const chat = {
    sid: 'sid-1', storedId: 'sid-1', streamId: null,
    retiredStreamId: 'stream-old', compressionContinuationId: null,
    executionGeneration: 7,
    running: false, runningRevision: 0, turn: null, info: null,
  };
  const gw = {
    open: true, received: new Map(), eventListeners: new Set(),
    request: async () => ({session_id: 'sid-1', active_stream_id: null,
      messages: [], running: false}),
    fail: (...args) => failed.push(args),
    requestHandler: null,
  };
  const ctx = {
    chat, gw, asks: new Map(), console,
    LAST_SESSION_KEY: 'last-session',
    localStorage: {setItem() {}, removeItem() {}, getItem() { return null; }},
    setTitle() {}, updateSubtitle() {}, addSystem() {}, addError() {},
    renderHistory() {}, addUser() {}, appendText(value) { appended.push(value); },
    appendReasoning() {}, setRunning(value) { chat.running = value; },
    onStatus(value) { statuses.push(value); },
    showApproval() { approvals += 1; },
    beginTurn() {}, sealSegment() {}, onComplete() {}, onToolStart() {},
    onToolComplete() {}, cancelAsk() {}, resolveAsk() {},
    retryAsk() {}, queueNextTurn() {}, loadSessions() {}, toast() {},
    textOf: value => String(value || ''),
    retireStream(streamId) {
      if (!chat.retiredStreamIds) chat.retiredStreamIds = new Set();
      chat.retiredStreamIds.add(streamId);
      chat.retiredStreamId = streamId;
      if (chat.streamId === streamId) chat.streamId = null;
      chat.executionGeneration = null;
    },
  };
  vm.createContext(ctx);
  vm.runInContext(source.slice(eventStart, eventEnd), ctx);
  vm.runInContext(source.slice(promptStart, promptEnd), ctx);
  vm.runInContext(source.slice(sessionStart, sessionEnd)
    + '\nthis.openSession = openSession;'
    + ' this.adoptJournalOwner = typeof adoptJournalOwner === "function" ? adoptJournalOwner : null;', ctx);
  const listener = Array.from(gw.eventListeners)[0];
  return {
    ctx, chat, gw, failed, appended, statuses,
    get approvals() { return approvals; }, listener,
  };
}

test('same-session recovery keeps old stream and execution fences until a replacement exists', async () => {
  const f = fencedRecoveryFixture();
  assert.equal(await f.ctx.openSession('sid-1', true), true);
  assert.equal(f.chat.retiredStreamId, 'stream-old');
  assert.equal(f.chat.executionGeneration, 7);
  assert.equal(f.listener({type: 'message.delta', session_id: 'sid-1', stream_id: 'stream-old',
    payload: {text: 'late old text'}}), false);
  assert.deepEqual(f.appended, []);
  f.gw.requestHandler({id: 'old-prompt', method: 'approval', params: {
    session_id: 'sid-1', stream_id: 'stream-old', execution_generation: 7,
  }});
  assert.equal(f.approvals, 0);
  assert.equal(f.failed.length, 1);
  assert.equal(f.failed[0][0], 'old-prompt');
});

test('opaque string execution generations remain valid prompt owner metadata', () => {
  const f = fencedRecoveryFixture();
  f.chat.streamId = 'stream-live';
  f.chat.retiredStreamId = null;
  f.chat.runId = 'run-1';
  f.chat.mirrorToken = 'mirror-1';
  f.chat.executionGeneration = 'generation-1';
  f.chat.runId = 'run-1';
  f.chat.mirrorToken = 'mirror-1';
  f.gw.requestHandler({id: 'live-prompt', method: 'approval', params: {
    session_id: 'sid-1', stream_id: 'stream-live', run_id: 'run-1', mirror_token: 'mirror-1',
    execution_generation: 'generation-1',
  }});
  assert.equal(f.approvals, 1);
  f.gw.requestHandler({id: 'stale-prompt', method: 'approval', params: {
    session_id: 'sid-1', stream_id: 'stream-live', run_id: 'run-1', mirror_token: 'mirror-1',
    execution_generation: 'generation-2',
  }});
  assert.equal(f.approvals, 1);
  assert.equal(f.failed.at(-1)[0], 'stale-prompt');
});

test('a safe incoming stream/run owner rehydrates missing optional current metadata', () => {
  const f = fencedRecoveryFixture();
  f.chat.streamId = 'stream-live';
  f.chat.retiredStreamId = null;
  f.chat.executionGeneration = 'generation-1';
  f.gw.requestHandler({id: 'incomplete-current-owner', method: 'approval', params: {
    session_id: 'sid-1', stream_id: 'stream-live', run_id: 'run-1',
    mirror_token: 'mirror-1', execution_generation: 'generation-1',
  }});
  assert.equal(f.approvals, 1);
  assert.equal(f.chat.runId, 'run-1');
  assert.equal(f.chat.mirrorToken, 'mirror-1');
});

test('prompt rendering fences a reused prompt id by run and mirror owner', () => {
  const f = fencedRecoveryFixture();
  f.chat.streamId = 'stream-live';
  f.chat.retiredStreamId = null;
  f.chat.executionGeneration = 'generation-1';
  f.chat.runId = 'run-1';
  f.chat.mirrorToken = 'mirror-1';
  f.gw.requestHandler({id: 'live-prompt', method: 'approval', params: {
    session_id: 'sid-1', stream_id: 'stream-live', run_id: 'run-1',
    mirror_token: 'mirror-1', execution_generation: 'generation-1',
  }});
  assert.equal(f.approvals, 1);
  f.gw.requestHandler({id: 'stale-prompt', method: 'approval', params: {
    session_id: 'sid-1', stream_id: 'stream-live', run_id: 'run-2',
    mirror_token: 'mirror-1', execution_generation: 'generation-1',
  }});
  assert.equal(f.approvals, 1);
  assert.equal(f.failed.at(-1)[0], 'stale-prompt');
});

test('recovered prompt with the pinned stream/run owner does not require optional tokens', () => {
  const f = fencedRecoveryFixture();
  f.chat.streamId = 'stream-pinned';
  f.chat.retiredStreamId = null;
  f.chat.runId = 'run-pinned';
  f.chat.mirrorToken = null;
  f.chat.executionGeneration = null;
  f.gw.requestHandler({id: 'pinned-prompt', method: 'approval', params: {
    session_id: 'sid-1', stream_id: 'stream-pinned', run_id: 'run-pinned',
  }});
  assert.equal(f.approvals, 1);
  assert.deepEqual(f.failed, []);
});

test('pinned local prompts remain answerable with stream scope and no synthetic run id', () => {
  const f = fencedRecoveryFixture();
  f.chat.streamId = 'stream-local';
  f.chat.retiredStreamId = null;
  f.chat.runId = null;
  f.chat.mirrorToken = null;
  f.chat.executionGeneration = null;
  f.gw.requestHandler({id: 'local-prompt', method: 'approval', params: {
    session_id: 'sid-1', stream_id: 'stream-local', _gateway_stream_scoped_prompt: true,
  }});
  assert.equal(f.approvals, 1);
  assert.deepEqual(f.failed, []);
  assert.equal(f.chat.runId, null);
});

test('gateway prompt owner remains answerable when local journal owner differs', () => {
  const f = fencedRecoveryFixture();
  assert.equal(typeof f.ctx.adoptJournalOwner, 'function');
  f.chat.streamId = 'stream-local';
  f.chat.retiredStreamId = null;
  f.chat.runId = null;
  f.chat.mirrorToken = null;
  f.chat.executionGeneration = null;
  f.ctx.adoptJournalOwner({
    session_id: 'sid-1', stream_id: 'stream-local', journal_run_id: 'journal-run-1',
  });
  assert.equal(f.chat.journalRunId, 'journal-run-1');
  assert.equal(f.chat.runId, null);
  f.gw.requestHandler({id: 'gateway-prompt', method: 'approval', params: {
    session_id: 'sid-1', stream_id: 'stream-local', run_id: 'gateway-run-1',
    _gateway_mirror_token: 'gateway-mirror-1', _gateway_execution_generation: 7,
    approval_id: 'prompt-1', command: 'echo hi', choices: ['once', 'deny'],
  }});
  assert.equal(f.approvals, 1);
  assert.deepEqual(f.failed, []);
});

test('session resume does not pair a new active stream with an older journal run', () => {
  const ownerStart = source.indexOf('  function ownerValue(');
  const ownerEnd = source.indexOf('  function promptOwnerMatches', ownerStart);
  assert.ok(ownerStart >= 0 && ownerEnd > ownerStart);
  const ctx = {};
  vm.createContext(ctx);
  vm.runInContext(source.slice(ownerStart, ownerEnd) + '\nthis.sessionResumeOwner = sessionResumeOwner;', ctx);
  const stale = ctx.sessionResumeOwner({
    session_id: 'sid-1',
    active_stream_id: 'stream-new',
    runtime_journal: {stream_id: 'run-old', run_id: 'run-old'},
  });
  assert.equal(stale.stream_id, 'stream-new');
  assert.equal(stale.journal_run_id, null);
  const current = ctx.sessionResumeOwner({
    session_id: 'sid-1',
    active_stream_id: 'run-current',
    runtime_journal: {stream_id: 'run-current', run_id: 'run-current'},
  });
  assert.equal(current.stream_id, 'run-current');
  assert.equal(current.journal_run_id, 'run-current');
});

test('prompt answers and recovery reject a stale full owner tuple', async () => {
  const promptStart = source.indexOf('  function addPromptRecoveryControl(');
  const promptEnd = source.indexOf('  const APPROVAL_LABELS', promptStart);
  const ownerStart = source.indexOf('  function ownerValue(');
  const ownerEnd = source.indexOf('  const SESSION_BOUND_PROMPTS', ownerStart);
  assert.ok(promptStart >= 0 && promptEnd > promptStart && ownerStart >= 0 && ownerEnd > ownerStart);
  const failed = [];
  let responses = 0;
  let retryButton = null;
  const node = () => ({
    dataset: {}, className: '', type: '', disabled: false,
    classList: {add() {}, remove() {}, contains() { return false; }},
    querySelector() { return null; }, querySelectorAll() { return []; },
    appendChild(child) { retryButton = child; },
  });
  const ctx = {
    chat: {sid: 'sid-1', streamId: 'stream-live', runId: 'run-2',
      mirrorToken: 'mirror-2', executionGeneration: 'generation-2'},
    asks: new Map(),
    el: node,
    isRetiredStream() { return false; },
    openSession: async () => { throw new Error('must not recover stale prompt'); },
    gw: {
      fail: (...args) => failed.push(args),
      respond: () => { responses += 1; return true; },
    },
  };
  vm.createContext(ctx);
  vm.runInContext(source.slice(promptStart, promptEnd) + source.slice(ownerStart, ownerEnd)
    + '\nthis.finishAsk = finishAsk; this.addPromptRecoveryControl = addPromptRecoveryControl;', ctx);
  const stale = {session_id: 'sid-1', stream_id: 'stream-live', run_id: 'run-1',
    mirror_token: 'mirror-1', execution_generation: 'generation-1', _gateway_inflight: true};
  const card = node();
  ctx.finishAsk({id: 'stale-answer', params: stale}, card, {choice: 'once'}, 'answered');
  assert.equal(responses, 0);
  assert.equal(failed[0][0], 'stale-answer');
  ctx.addPromptRecoveryControl({id: 'stale-recovery', params: stale}, node());
  assert.ok(retryButton);
  await retryButton.onclick();
  assert.equal(failed.at(-1)[0], 'stale-recovery');
});

test('stale prompt denial retains correlation when the scoped denial cannot be sent', () => {
  const ownerStart = source.indexOf('  function ownerValue(');
  const ownerEnd = source.indexOf('  // ───────────────────────────── sessions', ownerStart);
  assert.ok(ownerStart >= 0 && ownerEnd > ownerStart);
  const ctx = {
    chat: {sid: 'sid-1', streamId: 'stream-live', runId: 'run-2',
      mirrorToken: 'mirror-2', executionGeneration: 'generation-2',
      pendingPromptRecoveries: null},
    asks: new Map(),
    gw: {fail: () => false},
    isRetiredStream() { return false; },
  };
  vm.createContext(ctx);
  vm.runInContext('chat.pendingPromptRecoveries = new Map();', ctx);
  vm.runInContext(source.slice(ownerStart, ownerEnd)
    + '\nthis.requestHandler = gw.requestHandler;', ctx);
  ctx.requestHandler({id: 'old-prompt', method: 'approval', params: {
    session_id: 'sid-1', stream_id: 'stream-live', run_id: 'run-1',
    mirror_token: 'mirror-1', execution_generation: 'generation-1',
  }});
  assert.equal(ctx.chat.pendingPromptRecoveries.get('old-prompt').params.run_id, 'run-1');
});

test('stale prompt denial retains correlation while the bridge resolves exact cancellation', () => {
  const ownerStart = source.indexOf('  function ownerValue(');
  const ownerEnd = source.indexOf('  // ───────────────────────────── sessions', ownerStart);
  assert.ok(ownerStart >= 0 && ownerEnd > ownerStart);
  const ctx = {
    chat: {sid: 'sid-1', streamId: 'stream-live', runId: 'run-2',
      mirrorToken: null, executionGeneration: null,
      pendingPromptRecoveries: null},
    asks: new Map(),
    gw: {fail: () => true},
    isRetiredStream() { return false; },
  };
  vm.createContext(ctx);
  vm.runInContext('chat.pendingPromptRecoveries = new Map();', ctx);
  vm.runInContext(source.slice(ownerStart, ownerEnd)
    + '\nthis.requestHandler = gw.requestHandler;', ctx);
  ctx.requestHandler({id: 'old-prompt', method: 'approval', params: {
    session_id: 'sid-1', stream_id: 'stream-live', run_id: 'run-1',
  }});
  assert.equal(ctx.chat.pendingPromptRecoveries.get('old-prompt').params.run_id, 'run-1');
});

test('transient prompt answer send failure keeps correlation and exposes recovery', () => {
  const promptStart = source.indexOf('  function addPromptRecoveryControl(');
  const promptEnd = source.indexOf('  const APPROVAL_LABELS', promptStart);
  const ownerStart = source.indexOf('  function ownerValue(');
  const ownerEnd = source.indexOf('  const SESSION_BOUND_PROMPTS', ownerStart);
  const failed = [];
  let retryButton = null;
  const node = () => ({
    dataset: {}, className: '', type: '', disabled: false,
    classList: {add() {}, remove() {}, contains() { return false; }},
    querySelector() { return null; }, querySelectorAll() { return []; },
    appendChild(child) { retryButton = child; },
  });
  const ctx = {
    chat: {sid: 'sid-1', streamId: 'stream-live', runId: 'run-1',
      mirrorToken: 'mirror-1', executionGeneration: 'generation-1'},
    asks: new Map(), el: node, isRetiredStream() { return false; },
    openSession: async () => true,
    gw: {fail: (...args) => failed.push(args), respond: () => false},
  };
  vm.createContext(ctx);
  vm.runInContext(source.slice(promptStart, promptEnd) + source.slice(ownerStart, ownerEnd)
    + '\nthis.finishAsk = finishAsk;', ctx);
  const req = {id: 'transient-answer', params: {
    session_id: 'sid-1', stream_id: 'stream-live', run_id: 'run-1',
    mirror_token: 'mirror-1', execution_generation: 'generation-1',
  }};
  const card = node();
  ctx.finishAsk(req, card, {choice: 'once'}, 'answered');
  assert.equal(card.dataset.submitting, '1');
  assert.ok(retryButton);
  assert.equal(failed.length, 0);
});

test('session resume makes an uncertain prompt answerable again without a new admission', () => {
  const start = source.indexOf('  function refreshAsk(');
  const end = source.indexOf('  // Questions belong to the reply that asked them', start);
  assert.ok(start >= 0 && end > start);
  const buttons = [{disabled: true, classList: {contains() { return false; }}},
    {disabled: true, classList: {contains() { return false; }}}];
  const classes = new Set(['submitting']);
  const card = {
    dataset: {submitting: '1'},
    isConnected: true,
    parentNode: {},
    classList: {
      add(name) { classes.add(name); },
      remove(name) { classes.delete(name); },
      contains(name) { return classes.has(name); },
    },
    querySelector() { return null; },
    querySelectorAll() { return buttons; },
  };
  const ctx = {
    asks: new Map([['prompt-1', card]]),
    addPromptRecoveryControl() {},
  };
  vm.createContext(ctx);
  vm.runInContext(source.slice(start, end) + '\nthis.refreshAsk = refreshAsk;', ctx);
  const request = {id: 'prompt-1', params: {
    session_id: 'sid-1', stream_id: 'stream-1', run_id: 'run-1',
    _gateway_recovery: true,
  }};
  assert.equal(ctx.refreshAsk(request), true);
  assert.equal(card.dataset.submitting, '');
  assert.equal(classes.has('submitting'), false);
  assert.deepEqual(buttons.map(button => button.disabled), [false, false]);
});

test('numeric zero execution generations remain prompt owner metadata', () => {
  const start = source.indexOf('  function askCard(');
  const end = source.indexOf('  function finishAsk(', start);
  assert.ok(start >= 0 && end > start);
  const node = () => ({
    dataset: {},
    classList: {add() {}, remove() {}, contains() { return false; }},
    appendChild() {},
    querySelector() { return null; },
    querySelectorAll() { return []; },
    isConnected: true,
    parentNode: {},
  });
  const ctx = {
    chat: {sid: 'sid-1'}, asks: new Map(),
    el: () => node(), addPromptRecoveryControl() {},
  };
  vm.createContext(ctx);
  vm.runInContext(source.slice(start, end) + '\nthis.askCard = askCard;', ctx);
  const card = ctx.askCard({id: 'prompt-0', method: 'approval', params: {
    session_id: 'sid-1', execution_generation: 0,
  }}, 'Confirm');
  assert.equal(card.dataset.executionGeneration, '0');
});

test('stream recovery retires the raising stream before resume and never re-adopts it', async () => {
  const f = fencedRecoveryFixture();
  f.chat.streamId = 'stream-old';
  f.chat.retiredStreamId = null;
  let resolveResume;
  f.gw.request = () => new Promise(resolve => { resolveResume = resolve; });
  const recovering = f.ctx.recoverSessionFromStream('stream-old');
  await Promise.resolve();

  assert.equal(f.chat.retiredStreamId, 'stream-old');
  assert.equal(f.chat.streamId, null);
  assert.equal(f.listener({type: 'message.delta', session_id: 'sid-1', stream_id: 'stream-old',
    payload: {text: 'late old text'}}), false);
  assert.deepEqual(f.appended, []);
  f.gw.requestHandler({id: 'old-prompt', method: 'approval', params: {
    session_id: 'sid-1', stream_id: 'stream-old', execution_generation: 7,
  }});
  assert.equal(f.approvals, 0);
  assert.equal(f.failed.length, 1);

  resolveResume({session_id: 'sid-1', active_stream_id: null, messages: [], running: false});
  await recovering;
  assert.equal(f.chat.streamId, null);
  assert.equal(f.listener({type: 'tool.start', session_id: 'sid-1', stream_id: 'stream-old',
    payload: {name: 'late tool', tool_id: 'tool-1'}}), false);
  assert.equal(f.chat.streamId, null);
});

test('lifecycle SSE events preserve compression continuation and runtime state', () => {
  const f = fencedRecoveryFixture();
  f.chat.streamId = 'stream-live';
  f.chat.retiredStreamId = null;
  f.chat.running = true;

  f.listener({type: 'compressing', session_id: 'sid-1', stream_id: 'stream-live',
    payload: {message: 'Compressing context'}});
  f.listener({type: 'compressed', session_id: 'sid-1', stream_id: 'stream-live',
    payload: {
      old_session_id: 'sid-1', new_session_id: 'sid-next',
      continuation_session_id: 'sid-next', usage: {total_tokens: 12},
      message: 'Compression finished',
    }});
  f.listener({type: 'context_status', session_id: 'sid-1', stream_id: 'stream-live',
    payload: {prefill: {status: 'loaded', label: 'session recall'}}});
  f.listener({type: 'runtime_model', session_id: 'sid-1', stream_id: 'stream-live',
    payload: {model: 'hermes-test', provider: 'test-provider', fallback_active: false}});
  f.listener({type: 'state_saved', session_id: 'sid-1', stream_id: 'stream-live',
    payload: {kind: 'memory', action: 'saved'}});

  assert.equal(f.chat.compressionContinuationId, 'sid-next');
  assert.equal(f.chat.info.runtime_model.model, 'hermes-test');
  assert.equal(f.chat.info.runtime_model.provider, 'test-provider');
  assert.equal(f.chat.info.context_status.prefill.status, 'loaded');
  assert.equal(f.chat.info.state_saved.action, 'saved');
  assert.deepEqual(f.statuses.map(item => item.text), [
    'Compressing context', 'Compression finished', 'Context loaded: session recall',
  ]);
});

test('pending steer leftovers preserve their goal continuation when queued', () => {
  const f = fencedRecoveryFixture();
  const queued = [];
  f.ctx.queueNextTurn = (text, options) => queued.push({text, options});
  f.chat.streamId = 'stream-live';
  f.chat.retiredStreamId = null;
  f.listener({type: 'pending_steer_leftover', session_id: 'sid-1', stream_id: 'stream-live',
    payload: {text: 'finish the goal', continuation_id: 'goal-2'}});
  assert.equal(queued.length, 1);
  assert.equal(queued[0].text, 'finish the goal');
  assert.equal(queued[0].options.session_id, 'sid-1');
  assert.equal(queued[0].options.goal_continuation_id, 'goal-2');
});

test('compressed continuation is adopted before the next queued submission', async () => {
  const start = source.indexOf('  async function adoptCompressionContinuation(');
  const end = source.indexOf('  const queuedDraftSaves', start);
  assert.ok(start >= 0 && end > start);
  const calls = [];
  const queueItem = {session_id: 'sid-old', text: 'continue'};
  const ctx = {
    chat: {sid: 'sid-old', compressionContinuationId: 'sid-next'},
    openSession: async sid => {
      calls.push(sid);
      ctx.chat.sid = sid;
      return true;
    },
  };
  vm.createContext(ctx);
  vm.runInContext(source.slice(start, end)
    + '\nthis.adoptCompressionContinuation = adoptCompressionContinuation;', ctx);
  assert.equal(await ctx.adoptCompressionContinuation(queueItem), true);
  assert.deepEqual(calls, ['sid-next']);
  assert.equal(queueItem.session_id, 'sid-next');
  assert.equal(ctx.chat.compressionContinuationId, null);
});

test('reconnect preserves the already-applied live transcript and its client cursor', async () => {
  const f = sessionsFixture({session_id: 'sid-1', active_stream_id: 'stream-1', messages: [], running: true});
  assert.equal(await f.ctx.openSession('sid-1', true), true);
  assert.equal(f.renders.length, 0);
  assert.equal(f.calls[0].params.after_event_id, 'stream-1:5');
});

test('recovery rebuilds from the new snapshot and replaces the stale client cursor', async () => {
  const f = sessionsFixture({session_id: 'sid-1', active_stream_id: 'stream-1', messages: [], running: true,
    runtime_journal_snapshot: {stream_id: 'stream-1', last_event_id: 'stream-1:50', last_assistant_text: 'saved text'},
  });
  assert.equal(await f.ctx.openSession('sid-1', true, 'stream-1'), true);
  assert.equal(f.renders.length, 1);
  assert.deepEqual(f.text, ['saved text']);
  assert.equal(f.h.gw.received.get('stream-1').lastId, 'stream-1:50');
  assert.equal(f.calls[0].params.after_event_id, null);
  assert.equal(f.calls[0].params.recover_stream_id, 'stream-1');
});

test('cold session attachment renders the snapshot that owns its journal cursor', async () => {
  const f = sessionsFixture({session_id: 'sid-1', active_stream_id: 'stream-1', messages: [], running: true,
    runtime_journal_snapshot: {stream_id: 'stream-1', last_event_id: 'stream-1:50',
      last_assistant_text: 'already generated prefix', last_reasoning_text: 'saved reasoning'},
  });
  f.chat.streamId = null;
  f.h.gw.received.clear();
  await f.ctx.openSession('sid-1');
  assert.deepEqual(f.text, ['already generated prefix']);
  assert.deepEqual(f.reasoning, ['saved reasoning']);
  assert.equal(f.h.gw.received.get('stream-1').lastId, 'stream-1:50');
});

test('cold attachment restores completed and active tools before committing their journal cursor', async () => {
  const f = sessionsFixture({session_id: 'sid-1', active_stream_id: 'stream-1', messages: [], running: true,
    runtime_journal_snapshot: {stream_id: 'stream-1', last_event_id: 'stream-1:50', tool_calls: [
      {tid: 'tool-done', name: 'terminal', args: {command: 'example'}, snippet: 'saved failure', done: true, is_error: true},
      {tid: 'tool-active', name: 'read_file', args: {path: 'example.txt'}, done: false},
    ]},
  });
  f.chat.streamId = null;
  f.h.gw.received.clear();
  await f.ctx.openSession('sid-1');
  assert.deepEqual(f.tools.map(row => [row.type, row.value.tool_id]), [
    ['start', 'tool-done'], ['complete', 'tool-done'], ['start', 'tool-active'],
  ]);
  assert.equal(f.tools[1].value.summary, 'saved failure');
  assert.equal(f.tools[1].value.result.success, false);
  assert.equal(f.h.gw.received.get('stream-1').lastId, 'stream-1:50');
});

test('session resume consumes a durable compression continuation from the parent snapshot', async () => {
  const f = sessionsFixture({session_id: 'sid-1', active_stream_id: null, messages: [], running: false,
    continuation_session_id: 'sid-next'});
  f.chat.compressionContinuationId = null;
  assert.equal(await f.ctx.openSession('sid-1', true), true);
  assert.equal(f.chat.compressionContinuationId, 'sid-next');
});

test('journal sequence high-water prevents duplicate application beyond the bounded recent-ID cache', () => {
  const {gw} = gateway();
  let applied = 0;
  gw.eventListeners.add(() => { applied += 1; });
  const frame = n => JSON.stringify({method: 'event', stream: {stream_id: 'long', event_id: `long:${n}`, subscription_id: 'owner'}, params: {type: 'message.delta'}});
  for (let i = 1; i <= 4100; i++) gw.onFrame(frame(i));
  assert.ok(gw.received.get('long').ids.size <= 4096);
  gw.onFrame(frame(1));
  assert.equal(applied, 4100);
  assert.equal(gw.received.get('long').lastId, 'long:4100');
});

test('a delayed resume snapshot cannot resurrect a turn completed while GET was pending', async () => {
  const f = sessionsFixture(null);
  let resolve;
  f.h.gw.request = () => new Promise(done => { resolve = done; });
  const opening = f.ctx.openSession('sid-1', true);
  f.chat.running = false;
  f.chat.runningRevision += 1;
  f.chat.streamId = null;
  resolve({session_id: 'sid-1', active_stream_id: 'stream-1', messages: [], running: true});
  assert.equal(await opening, true);
  assert.equal(f.chat.running, false);
  assert.equal(f.chat.streamId, null);
  assert.equal(f.renders.length, 0);
});

test('a delayed quiet resume cannot clear a new turn when both snapshots have no stream id', async () => {
  const f = sessionsFixture(null);
  f.chat.streamId = null;
  f.chat.running = false;
  let resolve;
  f.h.gw.request = () => new Promise(done => { resolve = done; });
  const opening = f.ctx.openSession('sid-1', true);
  f.chat.running = true;
  f.chat.runningRevision += 1;
  resolve({session_id: 'sid-1', active_stream_id: null, messages: [], running: false});
  assert.equal(await opening, true);
  assert.equal(f.chat.running, true);
  assert.equal(f.chat.streamId, null);
  assert.equal(f.renders.length, 0);
});

test('a superseded reconnect resume cannot trigger the failure fallback for the newer session', async () => {
  const f = sessionsFixture(null);
  let resolve;
  f.h.gw.request = () => new Promise(done => { resolve = done; });
  const opening = f.ctx.openSession('session-a', true);
  f.ctx.sessionOpenGeneration += 1;
  f.chat.sid = 'session-b';
  f.chat.storedId = 'session-b';
  resolve({session_id: 'session-a', messages: [], running: false});
  assert.equal(await opening, true);
  assert.equal(f.chat.sid, 'session-b');
  assert.equal(f.chat.storedId, 'session-b');
  assert.equal(f.renders.length, 0);
});

test('a superseded reconnect resume failure cannot trigger the failure fallback for the newer session', async () => {
  const f = sessionsFixture(null);
  f.h.gw.request = () => Promise.reject(new Error('old session unavailable'));
  const opening = f.ctx.openSession('session-a', false);
  f.ctx.sessionOpenGeneration += 1;
  f.chat.sid = 'session-b';
  f.chat.storedId = 'session-b';
  assert.equal(await opening, true);
  assert.equal(f.chat.sid, 'session-b');
  assert.equal(f.chat.storedId, 'session-b');
});

test('session.create cannot adopt a response after the blank chat was superseded', async () => {
  const start = source.indexOf('  async function ensureSession(');
  const end = source.indexOf('  async function openSession(', start);
  assert.ok(start >= 0 && end > start);
  let resolve;
  const ctx = {
    chat: {sid: null}, sessionOpenGeneration: 0,
    gw: {request: () => new Promise(done => { resolve = done; })},
    adoptSnapshot(r) { ctx.chat.sid = r.session_id; },
  };
  vm.createContext(ctx);
  vm.runInContext(source.slice(start, end) + '\nthis.ensureSession = ensureSession;', ctx);
  const pending = ctx.ensureSession();
  ctx.sessionOpenGeneration += 1;
  ctx.chat.sid = 'session-b';
  resolve({session_id: 'session-a'});
  await assert.rejects(pending, /会话已经切换/);
  assert.equal(ctx.chat.sid, 'session-b');
});

test('new chat detaches without deleting the persisted previous session', () => {
  const start = source.indexOf('function newChat(');
  const end = source.indexOf('async function loadSessions(', start);
  assert.ok(start >= 0 && end > start);
  assert.doesNotMatch(source.slice(start, end), /session\.close/);
  assert.match(source, /function refreshAsk\(req\)/);
  assert.match(source, /if \(refreshAsk\(req\)\) return;/);
  assert.match(source, /card\.isConnected === false/);
  assert.match(source, /card\.dataset\.submitting === '1'/);
  assert.match(source, /recoveryPending/);
  assert.match(source, /recoveryInFlight\.streamId/);
  assert.match(source, /ev\.stream_id/);
  assert.match(source, /session\.interrupt/);
  assert.match(source, /SESSION_BOUND_PROMPTS/);
  assert.match(source, /delivery_uncertain/);
  assert.match(source, /return false;/);
  assert.match(source, /retiredStreamId/);
  assert.match(source, /executionGeneration/);
  assert.match(source, /retireStream\(/);
  assert.match(source, /sharedDeliveryQueued/);
  assert.match(source, /const detached =/);
  assert.match(source, /_gateway_inflight/);
  assert.match(source, /session\.title/);
  assert.match(source, /case 'pending_steer_leftover':/);
  assert.match(source, /case 'goal_continue':/);
  assert.match(source, /goal_continuation_id/);
  assert.match(source, /queuedMessages/);
});

test('new chat invalidates a pending submission so the next chat is not blocked', () => {
  const start = source.indexOf('function newChat(');
  const end = source.indexOf('async function loadSessions(', start);
  const ctx = {
    chat: {sid: null, storedId: null, streamId: null, info: null,
      submitting: true, submissionToken: 4, activeSubmissionToken: 4},
    sessionOpenGeneration: 2, ui: {input: {focus() {}}},
    invalidateSubmission() { ctx.chat.submissionToken += 1; ctx.chat.activeSubmissionToken = 0; ctx.chat.submitting = false; },
    setTitle() {}, rememberSession() {}, clearMessages() {}, setRunning() {}, closeDrawer() {},
  };
  vm.createContext(ctx);
  vm.runInContext(source.slice(start, end) + '\nthis.newChat = newChat;', ctx);
  ctx.newChat(false);
  assert.equal(ctx.chat.submitting, false);
  assert.equal(ctx.chat.activeSubmissionToken, 0);
  assert.match(source, /prev_session_id/);
  assert.match(source, /workspace_inherited_from_prev_session/);
});

function gateway() {
  const ctx = {console, setTimeout, clearTimeout, setInterval, clearInterval};
  vm.createContext(ctx);
  vm.runInContext(between('  class Gateway {', '  const gw = new Gateway();') + '\nthis.gw = new Gateway();', ctx);
  const writes = [];
  ctx.gw.ws = {readyState: 1, send: s => writes.push(JSON.parse(s))};
  return {gw: ctx.gw, writes};
}

test('connect errors tear down the failed socket and leave the gateway reconnectable', async () => {
  let socket;
  let closed = 0;
  const ctx = {
    console, setTimeout, clearTimeout, setInterval, clearInterval,
    WebSocket: class {
      constructor() { socket = this; this.readyState = 0; }
      close() { closed += 1; this.readyState = 3; }
    },
  };
  vm.createContext(ctx);
  vm.runInContext(between('  class Gateway {', '  const gw = new Gateway();')
    + '\nthis.Gateway = Gateway;', ctx);
  const gw = new ctx.Gateway();
  const connecting = gw.connect('ws://hermes.localhost:19123/api/ws');
  socket.onerror();
  await assert.rejects(connecting, /无法连接/);
  assert.equal(gw.ws, null);
  assert.equal(gw.state, 'closed');
  assert.equal(closed, 1);
});

test('close rejects and clears pending RPCs, marking prompt delivery uncertain', async () => {
  const {gw} = gateway();
  let closed = 0;
  gw.ws.close = () => { closed += 1; };
  const pending = gw.request('prompt.submit', {session_id: 'sid'}, 10000);
  gw.close();
  await assert.rejects(pending, error => error && error.data && error.data.delivery_uncertain === true);
  assert.equal(gw.pending.size, 0);
  assert.equal(closed, 1);
});

test('scoped prompt denial reports a disconnected transport to retain correlation', () => {
  const {gw} = gateway();
  gw.ws = null;
  assert.equal(gw.fail('prompt-1', -32001, 'stale owner'), false);
});

test('teardown isolates uncertain delivery metadata per pending RPC', async () => {
  const {gw} = gateway();
  const ordinary = gw.request('session.list', {}, 10000);
  const prompt = gw.request('prompt.submit', {session_id: 'sid'}, 10000);
  gw.close();
  await assert.rejects(ordinary, error => !error.data || error.data.delivery_uncertain !== true);
  await assert.rejects(prompt, error => error && error.data && error.data.delivery_uncertain === true);
  assert.equal(gw.pending.size, 0);
});

test('SSE replay is applied once and acknowledged only after the actual consumer succeeds', () => {
  const {gw, writes} = gateway();
  let count = 0;
  gw.eventListeners.add(() => { count += 1; });
  const frame = JSON.stringify({method: 'event', stream: {stream_id: 'stream-1', event_id: 'stream-1:2', subscription_id: 'owner-1'}, params: {type: 'message.delta', payload: {text: 'once'}}});
  gw.onFrame(frame);
  gw.onFrame(frame);
  assert.equal(count, 1);
  assert.equal(writes.filter(f => f.method === 'stream.ack').length, 2);
  assert.equal(writes[0].params.event_id, 'stream-1:2');
});

test('failed consumer does not acknowledge or deduplicate an unapplied SSE event', () => {
  const {gw, writes} = gateway();
  let fails = true;
  let applied = 0;
  gw.eventListeners.add(() => { if (fails) throw new Error('fixture failure'); applied += 1; });
  const frame = JSON.stringify({method: 'event', stream: {stream_id: 'stream-1', event_id: 'stream-1:3', subscription_id: 'owner-1'}, params: {type: 'message.delta', payload: {text: 'retry'}}});
  gw.onFrame(frame);
  assert.equal(writes.length, 0);
  fails = false;
  gw.onFrame(frame);
  assert.equal(applied, 1);
  assert.equal(writes.length, 1);
});

test('a later success cannot checkpoint or overtake a failed earlier stream consumer', () => {
  const {gw, writes} = gateway();
  const applied = [];
  let failed = false;
  let closed = 0;
  gw.ws.close = () => { closed += 1; };
  gw.eventListeners.add(event => {
    if (event.payload.number === 1 && !failed) { failed = true; throw new Error('intentional first-event failure'); }
    applied.push(event.payload.number);
  });
  const frame = n => JSON.stringify({method: 'event', stream: {
    stream_id: 'ordered', event_id: `ordered:${n}`, subscription_id: 'owner-1',
  }, params: {type: 'message.delta', payload: {number: n}}});
  gw.onFrame(frame(1));
  gw.onFrame(frame(2));
  assert.equal(writes.length, 0);
  assert.equal(closed, 1);
  gw.onFrame(frame(1));
  gw.onFrame(frame(2));
  assert.deepEqual(applied, [1, 2]);
  assert.equal(gw.received.get('ordered').lastId, 'ordered:2');
});

test('intentionally dropped stale SSE events are still acknowledged', () => {
  const {gw, writes} = gateway();
  gw.eventListeners.add(() => false);
  const frame = JSON.stringify({method: 'event', stream: {stream_id: 'stream-drop', event_id: 'stream-drop:1', subscription_id: 'owner-1'}, params: {type: 'message.delta', payload: {text: 'stale'}}});
  gw.onFrame(frame);
  assert.equal(writes.length, 1);
  assert.equal(writes[0].method, 'stream.ack');
  assert.equal(writes[0].params.event_id, 'stream-drop:1');
});
