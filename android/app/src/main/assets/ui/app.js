// Hermes for Android — mobile shell.
// Talks to the bundled /api/ws compatibility gateway over the pinned WebUI's
// authenticated REST/SSE API, and embeds that WebUI for settings.
(function () {
  'use strict';

  try {
    document.documentElement.dataset.theme = localStorage.getItem('hermes.android.theme') || 'sage';
    localStorage.setItem('hermes-locale', 'zh');
  } catch (_) {}

  const $ = (sel, root) => (root || document).querySelector(sel);
  const bridge = window.HermesAndroid || null;
  window.hermesHistoryBridgeAvailable = true;
  const bridgeNonce = new URLSearchParams(location.search).get('bridge') || '';
  const nativePending = new Map();
  let nativeSequence = 0;
  if (bridge) {
    bridge.onmessage = event => {
      try {
        const message = JSON.parse(event.data || '{}');
        const resolve = nativePending.get(message.id);
        if (!resolve) return;
        nativePending.delete(message.id);
        resolve(message.value === null ? null : message.value);
      } catch (_) { /* ignore malformed native replies */ }
    };
  }
  const native = (method, ...args) => {
    if (!bridge || typeof bridge.postMessage !== 'function') return Promise.resolve(null);
    const id = String(++nativeSequence);
    return new Promise(resolve => {
      const timer = setTimeout(() => {
        nativePending.delete(id);
        resolve(null);
      }, 3000);
      nativePending.set(id, value => {
        clearTimeout(timer);
        resolve(value);
      });
      try {
        bridge.postMessage(JSON.stringify({ id, nonce: bridgeNonce, method, args }));
      } catch (_) {
        clearTimeout(timer);
        nativePending.delete(id);
        resolve(null);
      }
    });
  };
  const MD = window.HermesMarkdown;
  const LAST_SESSION_KEY = 'hermes.android.lastSession';
  const QUEUED_MESSAGES_KEY = 'hermes.android.queuedMessages';

  function normalizeQueuedMessage(value) {
    if (!value || typeof value !== 'object') return null;
    const sessionId = String(value.session_id || '').trim();
    const text = String(value.text || '').trim();
    const attachments = Array.isArray(value.attachments)
      ? value.attachments.filter(item => item && typeof item === 'object').map(item => Object.assign({}, item))
      : [];
    if (!sessionId || (!text && !attachments.length)) return null;
    return {
      session_id: sessionId,
      text,
      submitted_text: String(value.submitted_text || '').trim() || text,
      attachments,
      goal_continuation_id: String(value.goal_continuation_id || '').trim(),
      operation_token: String(value.operation_token || '').trim(),
      delivery_uncertain: value.delivery_uncertain === true,
    };
  }

  function loadQueuedMessages() {
    try {
      const raw = JSON.parse(localStorage.getItem(QUEUED_MESSAGES_KEY) || '[]');
      if (!Array.isArray(raw)) return [];
      return raw.map(normalizeQueuedMessage).filter(Boolean).slice(-64);
    } catch (_) {
      return [];
    }
  }

  function saveQueuedMessages(items) {
    try {
      localStorage.setItem(QUEUED_MESSAGES_KEY, JSON.stringify(
        (items || []).map(normalizeQueuedMessage).filter(Boolean).slice(-64),
      ));
    } catch (_) { /* storage may be unavailable */ }
  }

  // ───────────────────────────── helpers ─────────────────────────────

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = text;
    return node;
  }

  function newOperationNonce() {
    try {
      if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') return crypto.randomUUID();
    } catch (_) { /* fall through to the local fallback */ }
    return Date.now().toString(36) + '-' + Math.random().toString(36).slice(2) + '-' +
      Math.random().toString(36).slice(2);
  }

  function toast(text) {
    if (bridge) native('toast', String(text));
    else console.log('[toast]', text);
  }

  function copy(text) {
    if (bridge) { native('copyText', text); return; }
    if (navigator.clipboard) navigator.clipboard.writeText(text).then(() => toast('已复制'));
  }

  function textOf(value) {
    if (value == null) return '';
    if (typeof value === 'string') return value;
    if (Array.isArray(value)) {
      return value.map(part => (typeof part === 'string' ? part : (part && (part.text || part.content)) || '')).join('');
    }
    if (typeof value === 'object') return value.text || value.content || JSON.stringify(value);
    return String(value);
  }

  function clip(s, n) {
    s = String(s || '');
    return s.length > n ? s.slice(0, n) + '\n…（已截断）' : s;
  }

  function relTime(sec) {
    if (!sec) return '';
    const d = Date.now() / 1000 - sec;
    if (d < 60) return '刚刚';
    if (d < 3600) return Math.floor(d / 60) + ' 分钟前';
    if (d < 86400) return Math.floor(d / 3600) + ' 小时前';
    if (d < 86400 * 7) return Math.floor(d / 86400) + ' 天前';
    const t = new Date(sec * 1000);
    return (t.getMonth() + 1) + '月' + t.getDate() + '日';
  }

  function fileToBase64(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => {
        const url = String(reader.result);
        resolve({ dataUrl: url, base64: url.slice(url.indexOf(',') + 1) });
      };
      reader.onerror = () => reject(reader.error || new Error('读取文件失败'));
      reader.readAsDataURL(file);
    });
  }

  async function attachmentEnvelope(sid, operationToken, file, base64) {
    const binary = atob(base64);
    const bytes = new Uint8Array(binary.length);
    for (let i = 0; i < binary.length; i += 1) bytes[i] = binary.charCodeAt(i);
    if (!window.crypto || !window.crypto.subtle) throw new Error('当前 WebView 不支持附件校验');
    const digest = await window.crypto.subtle.digest('SHA-256', bytes);
    const sha256 = Array.from(new Uint8Array(digest))
      .map(value => value.toString(16).padStart(2, '0')).join('');
    return {
      schema_version: 1,
      attachment_id: sha256,
      session_id: String(sid || '').trim(),
      operation_token: String(operationToken || '').trim(),
      filename: String(file.name || 'attachment'),
      mime: file.type || 'application/octet-stream',
      size: bytes.length,
      sha256,
    };
  }

  async function prepareAttachmentRows(sid, files, operationToken) {
    const rows = [];
    for (const file of files) {
      const data = await fileToBase64(file);
      rows.push({file, data, envelope: await attachmentEnvelope(sid, operationToken, file, data.base64)});
    }
    return rows;
  }

  // ───────────────────────────── runtime status ─────────────────────────────

  let status = { phase: 'idle', port: 0, token: '' };

  async function fetchStatus() {
    const res = await fetch('/__android/status.json', { cache: 'no-store' });
    return res.json();
  }

  // ───────────────────────────── gateway client ─────────────────────────────

  class Gateway {
    constructor() {
      this.ws = null;
      this.nextId = 0;
      this.pending = new Map();
      this.eventListeners = new Set();
      this.stateListeners = new Set();
      this.requestHandler = null;
      this.state = 'closed';
      this.pingTimer = null;
      this.received = new Map();
    }

    setState(state) {
      this.state = state;
      this.stateListeners.forEach(fn => fn(state));
    }

    connect(url) {
      return new Promise((resolve, reject) => {
        const ws = new WebSocket(url);
        this.ws = ws;
        this.setState('connecting');
        let settled = false;
        const timer = setTimeout(() => {
          if (settled) return;
          settled = true;
          try { ws.close(); } catch (_) { /* ignore */ }
          reject(new Error('连接超时'));
        }, 15000);
        ws.onopen = () => {
          if (settled) return;
          settled = true;
          clearTimeout(timer);
          this.setState('open');
          resolve();
        };
        ws.onerror = () => {
          if (settled) return;
          settled = true;
          clearTimeout(timer);
          const current = this.ws === ws;
          const error = new Error('无法连接到 Hermes');
          this.teardownSocket(ws, error);
          if (current) {
            this.stopPing();
            this.setState('closed');
          }
          try { ws.close(); } catch (_) { /* ignore */ }
          reject(error);
        };
        ws.onclose = ev => {
          const current = this.ws === ws;
          this.teardownSocket(ws, new Error('与 Hermes 的连接已断开'));
          if (!current) return;
          this.stopPing();
          if (!settled) {
            settled = true;
            clearTimeout(timer);
            reject(new Error('连接被关闭（' + ev.code + '）'));
          }
          this.setState('closed');
        };
        ws.onmessage = ev => { if (this.ws === ws) this.onFrame(ev.data); };
      });
    }

    close() {
      const ws = this.ws;
      this.teardownSocket(ws, new Error('与 Hermes 的连接已关闭'));
      this.stopPing();
      if (ws) { try { ws.close(); } catch (_) { /* ignore */ } }
      this.setState('closed');
    }

    teardownSocket(ws, reason) {
      const pending = [];
      for (const [id, call] of this.pending.entries()) {
        if (!ws || call.ws === ws) {
          this.pending.delete(id);
          clearTimeout(call.timer);
          pending.push(call);
        }
      }
      for (const call of pending) {
        // Give every waiter its own error object. Mutating one shared error for
        // a prompt would leak delivery_uncertain into unrelated RPCs.
        const error = reason instanceof Error
          ? Object.assign(new Error(reason.message), {
            name: reason.name,
            ...(reason.code == null ? {} : {code: reason.code}),
          })
          : new Error(String(reason || '连接已关闭'));
        if (call.method === 'prompt.submit' || call.method === 'session.interrupt') {
          error.data = Object.assign({}, error.data || {}, { delivery_uncertain: true });
        }
        call.reject(error);
      }
      if (this.ws === ws) this.ws = null;
    }

    get open() {
      return !!this.ws && this.ws.readyState === 1;
    }

    send(frame) {
      if (!this.open) throw new Error('未连接到 Hermes');
      this.ws.send(JSON.stringify(frame));
    }

    request(method, params, timeoutMs) {
      const timeout = timeoutMs == null ? 120000 : timeoutMs;
      return new Promise((resolve, reject) => {
        if (!this.open) {
          const error = new Error('未连接到 Hermes');
          if (method === 'prompt.submit' || method === 'session.interrupt') {
            error.data = { delivery_uncertain: true };
          }
          reject(error);
          return;
        }
        const id = 'm' + (++this.nextId);
        const timer = timeout > 0 ? setTimeout(() => {
          this.pending.delete(id);
          const error = new Error('请求超时：' + method);
          if (method === 'prompt.submit' || method === 'session.interrupt') {
            error.data = { delivery_uncertain: true };
          }
          reject(error);
        }, timeout) : null;
        this.pending.set(id, { resolve, reject, timer, method, ws: this.ws });
        try {
          this.send({ jsonrpc: '2.0', id, method, params: params || {} });
        } catch (e) {
          clearTimeout(timer);
          this.pending.delete(id);
          if (method === 'prompt.submit' || method === 'session.interrupt') {
            e.data = Object.assign({}, e.data || {}, { delivery_uncertain: true });
          }
          reject(e);
        }
      });
    }

    respond(id, result) {
      try {
        this.send({ jsonrpc: '2.0', id, result });
        return true;
      } catch (_) {
        return false;
      }
    }

    fail(id, code, message) {
      try {
        if (!this.open) return false;
        this.send({ jsonrpc: '2.0', id, error: { code, message } });
        return true;
      } catch (_) { /* socket gone */ }
      return false;
    }

    onFrame(data) {
      let frame;
      try { frame = JSON.parse(data); } catch (_) { return; }
      if (!frame || typeof frame !== 'object') return;
      const delivery = frame.stream;
      if (!delivery || !delivery.event_id || !delivery.stream_id) {
        this.applyFrame(frame);
        return;
      }
      let received = this.received.get(delivery.stream_id);
      if (!received) {
        received = { ids: new Set(), lastId: null, sequence: -1 };
        this.received.set(delivery.stream_id, received);
        while (this.received.size > 16) this.received.delete(this.received.keys().next().value);
      }
      // No later ACK may checkpoint over a consumer failure. Reconnect from the
      // last applied cursor; frames already read from that socket stay unacked.
      if (received.blockedId && received.blockedId !== delivery.event_id) return;
      const sequence = this.streamSequence(delivery.stream_id, delivery.event_id);
      if (!received.ids.has(delivery.event_id) && !(sequence !== null && sequence <= received.sequence)) {
        if (!this.applyFrame(frame)) {
          received.blockedId = delivery.event_id;
          if (this.ws && typeof this.ws.close === 'function') this.ws.close();
          return;
        }
        received.blockedId = null;
        received.ids.add(delivery.event_id);
        received.lastId = delivery.event_id;
        if (sequence !== null) received.sequence = sequence;
        while (received.ids.size > 4096) received.ids.delete(received.ids.keys().next().value);
      }
      try { this.send({ jsonrpc: '2.0', method: 'stream.ack', params: delivery }); }
      catch (_) { /* replay is deduplicated if this ACK is lost */ }
    }

    streamSequence(streamId, eventId) {
      const prefix = streamId + ':';
      const value = String(eventId || '');
      if (!value.startsWith(prefix) || !/^\d+$/.test(value.slice(prefix.length))) return null;
      const sequence = Number(value.slice(prefix.length));
      return Number.isSafeInteger(sequence) ? sequence : null;
    }

    resetStream(streamId, cursor) {
      this.received.delete(streamId);
      if (cursor) this.received.set(streamId, {
        ids: new Set([cursor]), lastId: cursor,
        sequence: this.streamSequence(streamId, cursor) ?? -1,
      });
    }

    applyFrame(frame) {
      if (frame.method === 'event' && frame.params) {
        const ev = Object.assign({}, frame.params, frame.stream ? { stream_id: frame.stream.stream_id } : {});
        if (ev.type === 'gateway.ready' && ev.payload && ev.payload.heartbeat) this.startPing();
        let failed = false;
        this.eventListeners.forEach(fn => {
          try { fn(ev); } catch (e) { failed = true; console.error(e); }
        });
        // A listener returning false is an intentional stale/session drop and
        // is still acknowledged. Exceptions are real consumer failures and
        // must remain replayable.
        return !failed;
      }
      if (frame.method && frame.id != null) {
        const req = {
          id: frame.id,
          method: frame.method,
          params: Object.assign({}, frame.params || {}, frame.stream ? { stream_id: frame.stream.stream_id } : {}),
        };
        let handled = false;
        try {
          handled = !!(this.requestHandler && this.requestHandler(req) !== false);
        } catch (e) {
          console.error(e);
          this.fail(frame.id, -32603, String(e && e.message || e));
          return false;
        }
        if (!handled) this.fail(frame.id, -32601, 'Android 客户端暂不支持此操作');
        return handled;
      }
      if (frame.id != null && this.pending.has(frame.id)) {
        const call = this.pending.get(frame.id);
        this.pending.delete(frame.id);
        clearTimeout(call.timer);
        if (frame.error) {
          const err = new Error(frame.error.message || 'Hermes 请求失败');
          err.code = frame.error.code;
          err.data = frame.error.data;
          call.reject(err);
        } else {
          call.resolve(frame.result);
        }
      }
      return true;
    }

    startPing() {
      this.stopPing();
      this.pingTimer = setInterval(() => {
        try {
          this.send({ jsonrpc: '2.0', id: 'hb' + Date.now(), method: 'gateway.ping', params: {} });
        } catch (_) { /* reconnect logic handles it */ }
      }, 15000);
    }

    stopPing() {
      if (this.pingTimer) clearInterval(this.pingTimer);
      this.pingTimer = null;
    }
  }

  const gw = new Gateway();

  // ───────────────────────────── chat state & rendering ─────────────────────────────

  const chat = {
    sid: null,        // live (runtime) session id
    storedId: null,   // stored session id (survives restarts)
    title: '',
    info: null,
    messageCount: 0,
    running: false,
    runningRevision: 0,
    streamId: null,
    runId: null,
    mirrorToken: null,
    // Local WebUI journal ownership is separate from a gateway prompt owner.
    journalRunId: null,
    journalMirrorToken: null,
    journalExecutionGeneration: null,
    retiredStreamId: null,
    retiredStreamIds: new Set(),
    streamFenceGenerations: new Map(),
    recoveryGeneration: 0,
    executionGeneration: null,
    compressionContinuationId: null,
    submitting: false,
    submissionToken: 0,
    activeSubmissionToken: 0,
    previousSessionId: null,
    previousWorkspace: null,
    previousProfile: null,
    turn: null,
    attachments: [],
    queuedMessages: loadQueuedMessages(),
    pendingPromptRecoveries: new Map(),
    queueDraining: false,
    queueDrainPending: null,
  };

  const ui = {
    messages: $('#messages'),
    empty: $('#empty'),
    input: $('#input'),
    send: $('#btn-send'),
    title: $('#title'),
    connDot: $('#conn-dot'),
    connText: $('#conn-text'),
    banner: $('#banner'),
    attachments: $('#attachments'),
    file: $('#file'),
  };

  function nearBottom() {
    const m = ui.messages;
    return m.scrollHeight - m.scrollTop - m.clientHeight < 120;
  }

  function scrollToBottom(force) {
    if (force || stickToBottom) ui.messages.scrollTop = ui.messages.scrollHeight;
  }

  let stickToBottom = true;
  ui.messages.addEventListener('scroll', () => { stickToBottom = nearBottom(); }, { passive: true });

  function append(node) {
    ui.empty.hidden = true;
    ui.messages.appendChild(node);
    scrollToBottom();
    return node;
  }

  function clearMessages() {
    for (const child of Array.from(ui.messages.children)) {
      if (child !== ui.empty) child.remove();
    }
    ui.empty.hidden = false;
    chat.turn = null;
  }

  function setTitle(title) {
    chat.title = title || '';
    ui.title.textContent = chat.title || 'Hermes';
  }

  function updateSubtitle() {
    const connected = gw.state === 'open';
    ui.connDot.className = 'dot ' + (connected ? (chat.running ? 'busy' : 'ok') : (status.phase === 'error' ? 'err' : 'busy'));
    if (!connected) {
      ui.connText.textContent = status.phase === 'running' ? '正在连接…' : phaseLabel(status.phase);
    } else {
      const model = chat.info && chat.info.model ? chat.info.model : '';
      ui.connText.textContent = chat.running ? '正在思考…' : (model || '已连接');
    }
  }

  function updateSendButton() {
    const hasText = ui.input.value.trim().length > 0 || chat.attachments.length > 0;
    const stopMode = chat.running && !hasText;
    ui.send.classList.toggle('stop', stopMode);
    ui.send.setAttribute('aria-label', stopMode ? '停止' : '发送');
    ui.send.disabled = chat.submitting || !gw.open || (!hasText && !chat.running);
  }

  function setRunning(running) {
    chat.running = running;
    chat.runningRevision += 1;
    updateSendButton();
    updateSubtitle();
  }

  function retireStream(streamId, generation) {
    if (!streamId) return;
    if (!(chat.retiredStreamIds instanceof Set)) chat.retiredStreamIds = new Set();
    if (!(chat.streamFenceGenerations instanceof Map)) chat.streamFenceGenerations = new Map();
    chat.retiredStreamIds.add(streamId);
    if (Number.isSafeInteger(generation)) chat.streamFenceGenerations.set(streamId, generation);
    chat.retiredStreamId = streamId;
    const ownsCurrentOwner = !chat.streamId || chat.streamId === streamId;
    if (chat.streamId === streamId) chat.streamId = null;
    if (ownsCurrentOwner) {
      chat.executionGeneration = null;
      chat.runId = null;
      chat.mirrorToken = null;
      chat.journalRunId = null;
      chat.journalMirrorToken = null;
      chat.journalExecutionGeneration = null;
    }
  }

  function invalidateSubmission() {
    chat.submissionToken += 1;
    chat.activeSubmissionToken = 0;
    chat.submitting = false;
    updateSendButton();
  }

  function addUser(text) {
    const wrap = el('div', 'msg user');
    wrap.appendChild(el('div', 'bubble', text));
    stickToBottom = true;
    return append(wrap);
  }

  function addSystem(text) {
    return append(el('div', 'msg system', text));
  }

  function addError(text) {
    const wrap = el('div', 'msg error');
    wrap.appendChild(el('div', 'body', text));
    return append(wrap);
  }

  function renderMarkdownInto(node, text, streaming) {
    node.innerHTML = MD.render(text);
    node.classList.toggle('cursor', !!streaming);
  }

  // A turn is one assistant reply: reasoning blocks, text segments and tool cards in order.
  function beginTurn() {
    if (chat.turn) return chat.turn;
    const wrap = el('div', 'msg assistant');
    append(wrap);
    chat.turn = {
      wrap,
      seg: null,
      segText: '',
      allText: [],
      reason: null,
      reasonText: '',
      tools: new Map(),
      statusEl: null,
      renderQueued: false,
      completed: false,
      completionPayload: null,
    };
    return chat.turn;
  }

  function clearStatus(turn) {
    if (turn && turn.statusEl) {
      turn.statusEl.remove();
      turn.statusEl = null;
    }
  }

  function scheduleRender(turn) {
    if (turn.renderQueued) return;
    turn.renderQueued = true;
    requestAnimationFrame(() => {
      turn.renderQueued = false;
      if (turn.seg) renderMarkdownInto(turn.seg, turn.segText, true);
      scrollToBottom();
    });
  }

  function sealSegment(turn) {
    if (turn.seg) {
      renderMarkdownInto(turn.seg, turn.segText, false);
      if (turn.segText.trim()) turn.allText.push(turn.segText);
    }
    turn.seg = null;
    turn.segText = '';
    turn.reason = null;
    turn.reasonText = '';
  }

  function appendText(text) {
    const turn = beginTurn();
    clearStatus(turn);
    if (!turn.seg) {
      turn.seg = el('div', 'body');
      turn.wrap.appendChild(turn.seg);
      turn.reason = null;
    }
    turn.segText += text;
    scheduleRender(turn);
  }

  function appendReasoning(text) {
    const turn = beginTurn();
    if (!turn.reason) {
      const det = document.createElement('details');
      det.className = 'reasoning';
      det.appendChild(el('summary', null, '思考过程'));
      det.appendChild(el('div', 'rtext'));
      if (turn.seg) turn.wrap.insertBefore(det, turn.seg); else turn.wrap.appendChild(det);
      turn.reason = det;
      turn.reasonText = '';
    }
    turn.reasonText += text;
    turn.reason.querySelector('.rtext').textContent = turn.reasonText;
    scrollToBottom();
  }

  function toolCard(name, context, running) {
    const det = document.createElement('details');
    det.className = 'tool' + (running ? ' running' : '');
    const sum = el('summary');
    sum.appendChild(el('span', 'tname', name || '工具'));
    sum.appendChild(el('span', 'tctx', context || ''));
    sum.appendChild(el('span', 'tstate', running ? ' ' : '完成'));
    det.appendChild(sum);
    return det;
  }

  function setToolResult(card, text, failed) {
    card.classList.remove('running');
    if (failed) card.classList.add('failed');
    card.querySelector('.tstate').textContent = failed ? '失败' : '完成';
    let pre = card.querySelector('pre');
    if (text) {
      if (!pre) { pre = el('pre'); card.appendChild(pre); }
      pre.textContent = clip(text, 6000);
    }
  }

  function argsPreview(p) {
    if (p.context) return p.context;
    if (p.preview) return p.preview;
    if (p.args_text) return p.args_text;
    if (p.args && typeof p.args === 'object') {
      const vals = Object.values(p.args).filter(v => typeof v === 'string');
      if (vals.length) return vals[0];
    }
    return '';
  }

  function onToolStart(p) {
    const turn = beginTurn();
    clearStatus(turn);
    sealSegment(turn);
    const card = toolCard(p.name, argsPreview(p), true);
    turn.wrap.appendChild(card);
    turn.tools.set(p.tool_id, card);
    scrollToBottom();
  }

  function onToolComplete(p) {
    const turn = beginTurn();
    let card = turn.tools.get(p.tool_id);
    if (!card) {
      card = toolCard(p.name, argsPreview(p), false);
      turn.wrap.appendChild(card);
    }
    const result = p.summary || p.result_text || (p.result != null ? textOf(p.result) : '');
    const failed = p.result && typeof p.result === 'object' && (p.result.error || p.result.success === false);
    let body = result;
    if (p.inline_diff) body = (body ? body + '\n\n' : '') + p.inline_diff;
    setToolResult(card, body, !!failed);
  }

  function onStatus(p) {
    if (!chat.running) return;
    const turn = beginTurn();
    if (!turn.statusEl) {
      turn.statusEl = el('div', 'status-line');
      turn.wrap.appendChild(turn.statusEl);
    }
    turn.statusEl.textContent = p.text || '';
    scrollToBottom();
  }

  function onComplete(p) {
    const turn = beginTurn();
    clearStatus(turn);
    const terminal = !!(p && (
      p.stream_end === true || p.terminal === true || p.cancelled === true
    ));
    if (!turn.completed) {
      if (!turn.segText && !turn.allText.length && p) {
        const finalText = textOf(p.text);
        if (finalText) appendText(finalText);
      }
      if (p && p.reasoning && !turn.wrap.querySelector('details.reasoning')) {
        appendReasoning(p.reasoning);
      }
      sealSegment(turn);
      turn.completed = true;
      turn.completionPayload = p ? Object.assign({}, p) : null;
    } else if (p) {
      turn.completionPayload = Object.assign({}, turn.completionPayload || {}, p);
    }
    if (!terminal) {
      scrollToBottom();
      return;
    }
    const completion = Object.assign({}, turn.completionPayload || {}, p || {});
    if (completion.status === 'error') {
      const why = completion.error || completion.message || completion.failure_reason
        || completion.warning || '本轮对话出错';
      const box = el('div', 'body');
      box.style.color = 'var(--err)';
      box.textContent = '⚠ ' + why;
      turn.wrap.appendChild(box);
      if (completion.setup_required === true) {
        providerAuthRequired = true;
        showSetupBanner('服务商认证失败', why);
      }
    } else if (completion.status === 'interrupted') {
      turn.wrap.appendChild(el('div', 'meta', '已中断'));
    } else if (completion.warning) {
      turn.wrap.appendChild(el('div', 'meta', completion.warning));
    }
    const meta = el('div', 'meta');
    const full = turn.allText.join('\n\n');
    if (full) {
      const copyBtn = el('button', null, '复制');
      copyBtn.type = 'button';
      copyBtn.onclick = () => copy(full);
      meta.appendChild(copyBtn);
      const shareBtn = el('button', null, '分享');
      shareBtn.type = 'button';
      shareBtn.onclick = () => native('shareText', full);
      if (bridge) meta.appendChild(shareBtn);
    }
    const usage = completion.usage;
    if (usage && (usage.total_tokens || usage.output_tokens)) {
      meta.appendChild(el('span', null, (usage.total_tokens || ((usage.input_tokens || 0) + (usage.output_tokens || 0))) + ' 令牌'));
    }
    if (meta.childNodes.length) turn.wrap.appendChild(meta);
    chat.turn = null;
    retireStream(chat.streamId);
    setRunning(false);
    scrollToBottom();
    drainQueuedMessages();
  }

  // Rebuild a transcript returned by session.resume / session.create.
  function renderHistory(messages) {
    clearMessages();
    let turn = null;
    for (const m of messages || []) {
      if (!m || m.display_kind === 'hidden') continue;
      const text = m.text != null ? m.text : textOf(m.content);
      if (m.role === 'user') {
        chat.turn = null;
        turn = null;
        if (text) addUser(text);
      } else if (m.role === 'assistant') {
        turn = beginTurn();
        if (m.reasoning) {
          appendReasoning(m.reasoning);
        }
        if (text) {
          appendText(text);
          sealSegment(turn);
        }
      } else if (m.role === 'tool') {
        turn = beginTurn();
        sealSegment(turn);
        const card = toolCard(m.name, m.context || '', false);
        turn.wrap.appendChild(card);
        setToolResult(card, clip(text, 4000), false);
      }
    }
    if (chat.turn) {
      sealSegment(chat.turn);
      chat.turn = null;
    }
    requestAnimationFrame(() => scrollToBottom(true));
  }

  // ───────────────────────────── gateway events ─────────────────────────────

  const GLOBAL_EVENTS = new Set(['gateway.ready', 'skin.changed', 'setup.ready', 'sessions.changed', 'notification.show']);

  function isRetiredStream(streamId) {
    if (!streamId) return false;
    const retired = chat.retiredStreamIds instanceof Set && chat.retiredStreamIds.has(streamId);
    const legacy = chat.retiredStreamId === streamId;
    const generation = chat.streamFenceGenerations instanceof Map
      ? chat.streamFenceGenerations.get(streamId) : null;
    const recoveryFence = Number.isSafeInteger(generation)
      && Number.isSafeInteger(chat.recoveryGeneration)
      && generation <= chat.recoveryGeneration
      && (recoveryInFlight || recoveryPending);
    return retired || legacy || recoveryFence;
  }

  let recoverySerial = 0;
  let recoveryInFlight = null;
  let recoveryPending = null;
  async function recoverSessionFromStream(streamId) {
    const sessionId = chat.storedId;
    if (!streamId || !sessionId || !gw.open) return;
    const expectedStreamId = streamId;
    if (recoveryInFlight && recoveryInFlight.sessionId === sessionId
        && recoveryInFlight.streamId === streamId) {
      retireStream(expectedStreamId, recoveryInFlight.token);
      return;
    }
    if (recoveryPending && recoveryPending.sessionId === sessionId
        && recoveryPending.streamId === streamId) return;
    const token = ++recoverySerial;
    chat.recoveryGeneration = token;
    retireStream(expectedStreamId, token);
    if (recoveryInFlight) {
      // A newer recovery supersedes every stream that could still be speaking:
      // the in-flight stream and any stream already installed in the UI.
      retireStream(recoveryInFlight.streamId, token);
      if (chat.streamId) retireStream(chat.streamId, token);
      recoveryPending = { sessionId, streamId, token };
      return;
    }
    recoveryInFlight = { sessionId, streamId, token };
    addSystem('流式连接中断，正在恢复会话记录…');
    try {
      const ok = await openSession(sessionId, true, streamId, token, expectedStreamId);
      if (token !== recoverySerial || chat.storedId !== sessionId
          || (chat.streamId && chat.streamId !== expectedStreamId)) return;
      if (!ok) addError('会话恢复失败，请重新打开当前会话。');
      else addSystem('已恢复到服务端保存的会话记录；缺失的实时片段可能无法补全。');
    } catch (error) {
      if (token === recoverySerial && chat.storedId === sessionId
          && (!chat.streamId || chat.streamId === expectedStreamId)) {
        addError('会话恢复失败：' + (error.message || error));
      }
    } finally {
      const inFlight = recoveryInFlight && recoveryInFlight.token === token
        ? recoveryInFlight : null;
      if (inFlight) recoveryInFlight = null;
      const pending = recoveryPending;
      recoveryPending = null;
      const currentStreamId = chat.streamId;
      const canRetryPending = pending && gw.open && chat.storedId === pending.sessionId
        && (!currentStreamId || currentStreamId === pending.streamId
            || (inFlight && currentStreamId === inFlight.streamId));
      if (canRetryPending) {
        setTimeout(() => recoverSessionFromStream(pending.streamId), 0);
      }
    }
  }

  function recordLifecycle(name, payload) {
    chat.info = Object.assign({}, chat.info || {}, { [name]: payload });
    updateSubtitle();
  }

  function noteCompression(payload) {
    const p = payload || {};
    const currentSessionId = String(chat.storedId || chat.sid || '');
    const originSessionId = String(p.old_session_id || p.session_id || currentSessionId);
    const continuationSessionId = String(
      p.new_session_id || p.continuation_session_id || '',
    );
    recordLifecycle('compressed', p);
    if (p.usage) chat.info.usage = p.usage;
    if (continuationSessionId && continuationSessionId !== currentSessionId
        && (!originSessionId || originSessionId === currentSessionId)) {
      chat.compressionContinuationId = continuationSessionId;
    } else if (!continuationSessionId || continuationSessionId === currentSessionId) {
      chat.compressionContinuationId = null;
    }
  }

  gw.eventListeners.add(ev => {
    const type = ev.type;
    const p = ev.payload || {};
    const streamAnnouncement = type === 'server_turn_started';
    if (!GLOBAL_EVENTS.has(type) && ev.session_id && ev.session_id !== chat.sid) {
      if (type === 'session.title' && p.session_id === chat.storedId) setTitle(p.title);
      return false;
    }
    const allowRetiredTitle = type === 'session.title' && p.session_id === chat.storedId;
    if (ev.stream_id && !allowRetiredTitle && !streamAnnouncement && (
      isRetiredStream(ev.stream_id)
      || (chat.streamId && ev.stream_id !== chat.streamId)
    )) return false;
    if (type === 'provider.auth') {
      if (p.suppressed !== true && p.setup_required === true) {
        providerAuthRequired = true;
        showSetupBanner('服务商认证失败', p.message || '请打开服务商设置检查 API Key 和认证配置后再试。');
      }
      return true;
    }
    if (ev.stream_id && type !== 'session.recovery' && type !== 'session.title' && !streamAnnouncement) {
      if (!chat.streamId || chat.streamId !== ev.stream_id) {
        chat.executionGeneration = null;
        chat.runId = null;
        chat.mirrorToken = null;
        chat.journalRunId = null;
        chat.journalMirrorToken = null;
        chat.journalExecutionGeneration = null;
      }
      chat.streamId = ev.stream_id;
      adoptPromptOwner(Object.assign({}, p, {stream_id: ev.stream_id}));
    }
    switch (type) {
      case 'server_turn_started':
        if (p.stream_id && (p.stream_id !== chat.streamId || !chat.running)) {
          setRunning(true);
          recoverSessionFromStream(p.stream_id);
        }
        break;
      case 'message.start':
        setRunning(true);
        beginTurn();
        break;
      case 'message.delta':
        if (!chat.running) setRunning(true);
        appendText(p.text || '');
        break;
      case 'reasoning.delta':
      case 'thinking.delta':
      case 'reasoning.available':
        appendReasoning(p.text || '');
        break;
      case 'message.interim':
        if (!p.already_streamed && p.text) appendText(p.text);
        if (chat.turn) sealSegment(chat.turn);
        break;
      case 'session.recovery':
        recoverSessionFromStream(p.stream_id);
        break;
      case 'compressing':
        if (!chat.running) setRunning(true);
        onStatus({ text: p.message || '正在压缩上下文…' });
        recordLifecycle('compressing', p);
        break;
      case 'compressed':
        noteCompression(p);
        onStatus({ text: p.message || '上下文压缩完成' });
        break;
      case 'context_status': {
        recordLifecycle('context_status', p);
        const prefill = p.prefill || {};
        if (prefill.status === 'loaded') {
          onStatus({ text: 'Context loaded: ' + (prefill.label || 'session recall') });
        } else if (prefill.status === 'error') {
          onStatus({ text: 'Context unavailable: ' + (prefill.label || 'session recall') });
        }
        break;
      }
      case 'runtime_model':
        recordLifecycle('runtime_model', p);
        chat.info = Object.assign({}, chat.info || {}, {
          model: p.model || chat.info.model || '',
          provider: p.provider || chat.info.provider || '',
        });
        updateSubtitle();
        break;
      case 'state_saved':
        recordLifecycle('state_saved', p);
        break;
      case 'todo_state':
      case 'title_status':
      case 'metering':
      case 'memory_status':
        recordLifecycle(type, p);
        break;
      case 'message.complete':
        onComplete(p);
        break;
      case 'tool.start':
        onToolStart(p);
        break;
      case 'tool.complete':
        onToolComplete(p);
        break;
      case 'tool.generating':
        onStatus({ text: '正在准备调用 ' + (p.name || '工具') + '…' });
        break;
      case 'status.update':
        onStatus(p);
        break;
      case 'error':
        addError(p.message || '发生错误');
        break;
      case 'notice':
        if (p.message) addSystem(p.message);
        break;
      case 'notification.show':
        if (p.text && (p.level === 'error' || p.level === 'warn')) toast(p.text);
        break;
      case 'session.title':
        if (!p.session_id || p.session_id === chat.storedId) setTitle(p.title);
        break;
      case 'session-updated': {
        const count = Number(p.message_count);
        if (chat.storedId && (!Number.isFinite(count) || count > chat.messageCount)) {
          openSession(chat.storedId, true);
        }
        break;
      }
      case 'bg_task_complete':
        if (p.stream_id && (p.stream_id !== chat.streamId || !chat.running)) {
          recoverSessionFromStream(p.stream_id);
        } else if (chat.storedId) {
          openSession(chat.storedId, true);
        }
        break;
      case 'goal':
        if (p.message) addSystem(p.message);
        break;
      case 'pending_steer_leftover':
        queueNextTurn(p.text, {
          session_id: ev.session_id || p.session_id,
          goal_continuation_id: p.continuation_id || p.goal_continuation_id || '',
        });
        break;
      case 'goal_continue':
        queueNextTurn(p.continuation_prompt || p.text, {
          session_id: ev.session_id || p.session_id,
          goal_continuation_id: p.continuation_id || p.goal_continuation_id || '',
        });
        break;
      case 'session.info':
        chat.info = Object.assign({}, chat.info || {}, p);
        if (p.title) setTitle(p.title);
        if (typeof p.running === 'boolean' && !p.running && chat.running && !chat.turn) setRunning(false);
        updateSubtitle();
        break;
      case 'request.cancel':
        cancelAsk(p.id);
        break;
      case 'prompt.resolved':
        resolveAsk(p);
        break;
      case 'prompt.error':
        retryAsk(p);
        break;
      case 'sessions.changed':
        if (!$('#drawer').hidden) loadSessions();
        break;
      default:
        break;
    }
  });

  // ───────────────────────────── server → client questions ─────────────────────────────

  const asks = new Map();


  function cancelAsk(id) {
    const card = asks.get(id);
    if (card) {
      card.classList.add('done');
      asks.delete(id);
    }
  }

  function resolveAsk(payload) {
    const id = payload && payload.request_id;
    const card = asks.get(id);
    dropPromptCorrelation(id);
    if (!card) return;
    card.classList.remove('submitting');
    card.classList.add('done');
    const label = card.dataset.responseLabel;
    if (label) card.appendChild(el('div', 'muted', label));
    asks.delete(id);
  }

  function retryAsk(payload) {
    const id = payload && payload.request_id;
    const card = asks.get(id);
    if (!card) return;
    card.dataset.submitting = '';
    card.classList.remove('submitting');
    let error = card.querySelector('.ask-error');
    if (!error) {
      error = el('div', 'ask-error');
      card.appendChild(error);
    }
    error.textContent = '提交失败：' + (payload.message || '请重试');
    if (payload.delivery_uncertain === true) {
      const request = card._promptRequest || {
        id,
        params: {
          session_id: card.dataset.sessionId,
          run_id: card.dataset.runId,
          mirror_token: card.dataset.mirrorToken,
          stream_id: card.dataset.streamId,
          execution_generation: card.dataset.executionGeneration,
        },
      };
      addPromptRecoveryControl(request, card, true);
      card.dataset.submitting = '1';
      card.classList.add('submitting');
      card.querySelectorAll('button').forEach(button => {
        button.disabled = !button.classList.contains('prompt-recovery-retry');
      });
      return;
    }
    if (payload.retryable === false) {
      dropPromptCorrelation(id);
      card.classList.add('done');
      asks.delete(id);
      return;
    }
    card.querySelectorAll('button').forEach(button => { button.disabled = false; });
  }

  function refreshAsk(req) {
    const card = asks.get(req.id);
    if (!card) return false;
    addPromptRecoveryControl(req, card);
    const detached = card.isConnected === false || !card.parentNode;
    if (detached) {
      const inFlight = card.dataset.submitting === '1';
      asks.delete(req.id);
      if (inFlight) req.params = Object.assign({}, req.params || {}, { _gateway_inflight: true });
      return false;
    }
    if (card.dataset.submitting === '1') {
      // A resumed prompt is still pending on the server. The previous answer
      // may have reached the bridge, so keep the same request correlation but
      // make the exact prompt answerable again; do not create a new admission.
      if (req.params && (req.params._gateway_inflight === true
        || req.params._gateway_recovery === true)) {
        card.dataset.submitting = '';
        card.dataset.responseLabel = '';
        card.classList.remove('submitting');
        card.querySelectorAll('button').forEach(button => { button.disabled = false; });
        return true;
      }
      card.querySelectorAll('button').forEach(button => {
        button.disabled = !button.classList.contains('prompt-recovery-retry');
      });
      return true;
    }
    if (card.classList.contains('done')) {
      asks.delete(req.id);
      return false;
    }
    card.dataset.submitting = '';
    card.dataset.responseLabel = '';
    card.classList.remove('submitting');
    card.querySelectorAll('button').forEach(button => { button.disabled = false; });
    return true;
  }

  // Questions belong to the reply that asked them, so later tool cards and text follow them.
  function placeAsk(card) {
    if (chat.turn) {
      clearStatus(chat.turn);
      sealSegment(chat.turn);
      chat.turn.wrap.appendChild(card);
    } else {
      append(card);
    }
    if (card.dataset.submitting === '1') {
      card.querySelectorAll('button').forEach(button => {
        button.disabled = !button.classList.contains('prompt-recovery-retry');
      });
    }
    scrollToBottom(true);
  }

  function addPromptRecoveryControl(req, card, force) {
    if (!req.params || (!force && !req.params._gateway_inflight)
        || card.querySelector('.prompt-recovery-retry')) return;
    const retry = el('button', null, '重新检查原提交');
    retry.type = 'button';
    retry.className = 'prompt-recovery-retry';
    retry.onclick = async () => {
      retry.disabled = true;
      if (!promptOwnerMatches(req.params)) {
        if (rejectStalePrompt(req, card)) return;
        retry.disabled = false;
        return;
      }
      const sid = String(req.params.session_id || card.dataset.sessionId || '');
      const ok = sid && await openSession(sid, true);
      if (!ok || asks.get(req.id) === card) retry.disabled = false;
    };
    card.appendChild(retry);
  }

  function askCard(req, title) {
    const card = el('div', 'ask');
    card._promptRequest = req;
    card.dataset.sessionId = String((req.params && req.params.session_id) || chat.sid || '');
    card.dataset.promptKind = String(req.method || '');
    const promptParams = req.params || {};
    for (const [key, value] of Object.entries({
      runId: promptParams.run_id ?? promptParams.runId,
      mirrorToken: promptParams.mirror_token ?? promptParams.mirrorToken ?? promptParams._gateway_mirror_token,
      streamId: promptParams.stream_id ?? promptParams.streamId,
      executionGeneration: promptParams.execution_generation ?? promptParams.generation ?? promptParams._gateway_execution_generation,
    })) {
      if (value != null && String(value) !== '') card.dataset[key] = String(value);
    }
    if (req.params && req.params._gateway_inflight) {
      card.dataset.submitting = '1';
      card.classList.add('submitting');
    }
    card.appendChild(el('div', 'ask-title', title));
    addPromptRecoveryControl(req, card);
    asks.set(req.id, card);
    return card;
  }

  function finishAsk(req, card, result, label) {
    if (card.dataset.submitting === '1') return;
    if (!promptOwnerMatches(req.params)) {
      rejectStalePrompt(req, card);
      return;
    }
    card.dataset.submitting = '1';
    card.dataset.responseLabel = label || '';
    card.classList.add('submitting');
    card.querySelectorAll('button').forEach(button => { button.disabled = true; });
    if (gw.respond(req.id, result) === false) {
      retainPromptCorrelation(req);
      req.params = Object.assign({}, req.params || {}, { _gateway_inflight: true });
      card._promptRequest = req;
      let error = card.querySelector('.ask-error');
      if (!error) {
        error = el('div', 'ask-error');
        card.appendChild(error);
      }
      error.textContent = '发送失败：连接已断开，请恢复会话后重试。';
      addPromptRecoveryControl(req, card, true);
      card.querySelectorAll('button').forEach(button => {
        button.disabled = !button.classList.contains('prompt-recovery-retry');
      });
    }
  }

  const APPROVAL_LABELS = { once: '允许一次', session: '本会话允许', always: '始终允许', deny: '拒绝' };

  function showApproval(req) {
    const p = req.params;
    if (refreshAsk(req)) return;
    const card = askCard(req, '需要你的确认');
    if (p.description) card.appendChild(el('div', null, p.description));
    if (p.command) card.appendChild(el('pre', null, p.command));
    const choices = el('div', 'choices');
    const offered = (p.choices && p.choices.length) ? p.choices : ['once', 'deny'];
    for (const choice of offered) {
      const b = el('button', choice === 'once' ? 'primary' : '', APPROVAL_LABELS[choice] || choice);
      b.type = 'button';
      b.onclick = () => finishAsk(req, card, { choice }, '已选择：' + (APPROVAL_LABELS[choice] || choice));
      choices.appendChild(b);
    }
    card.appendChild(choices);
    placeAsk(card);
  }

  function questionBlock(q, onAnswer) {
    const box = el('div');
    box.appendChild(el('div', null, q.question));
    const input = document.createElement('textarea');
    input.rows = 2;
    input.placeholder = '输入回答…';
    const choices = el('div', 'choices');
    for (const c of q.choices || []) {
      const b = el('button', null, c);
      b.type = 'button';
      b.onclick = () => {
        if (q.multi_select) {
          b.classList.toggle('primary');
        } else {
          onAnswer(c);
        }
      };
      choices.appendChild(b);
    }
    box.appendChild(choices);
    box.appendChild(input);
    box.value = () => {
      if (q.multi_select) {
        const picked = Array.from(choices.querySelectorAll('button.primary')).map(b => b.textContent);
        if (picked.length) return picked.join(', ');
      }
      return input.value.trim();
    };
    return box;
  }

  function showClarify(req) {
    const p = req.params;
    if (refreshAsk(req)) return;
    const card = askCard(req, 'Hermes 想确认一下');
    const actions = el('div', 'choices');
    if (Array.isArray(p.questions) && p.questions.length) {
      const blocks = p.questions.map(q => {
        const block = questionBlock(q, () => {});
        card.appendChild(block);
        return { q, block };
      });
      const submit = el('button', 'primary', '提交');
      submit.type = 'button';
      submit.onclick = () => {
        const answers = {};
        for (const { q, block } of blocks) answers[q.qid] = block.value();
        finishAsk(req, card, { answers }, '已回答');
      };
      actions.appendChild(submit);
    } else {
      const block = questionBlock({ question: p.question || '', choices: p.choices, multi_select: p.multi_select },
        answer => finishAsk(req, card, { answer }, '已回答：' + answer));
      card.appendChild(block);
      const submit = el('button', 'primary', '回答');
      submit.type = 'button';
      submit.onclick = () => finishAsk(req, card, { answer: block.value() }, '已回答');
      actions.appendChild(submit);
    }
    const skip = el('button', null, '跳过');
    skip.type = 'button';
    skip.onclick = () => finishAsk(req, card, Array.isArray(p.questions) ? {} : { answer: '' }, '已跳过');
    actions.appendChild(skip);
    card.appendChild(actions);
    placeAsk(card);
  }

  function showValuePrompt(req, title, hint, secret) {
    if (refreshAsk(req)) return;
    const card = askCard(req, title);
    if (hint) card.appendChild(el('div', null, hint));
    const input = document.createElement('input');
    input.type = secret ? 'password' : 'text';
    card.appendChild(input);
    const actions = el('div', 'choices');
    const ok = el('button', 'primary', '提交');
    ok.type = 'button';
    ok.onclick = () => finishAsk(req, card, { value: input.value }, '已提交');
    const skip = el('button', null, '跳过');
    skip.type = 'button';
    skip.onclick = () => finishAsk(req, card, { value: '' }, '已跳过');
    actions.appendChild(ok);
    actions.appendChild(skip);
    card.appendChild(actions);
    placeAsk(card);
  }

  function ownerValue(value) {
    if (value == null) return null;
    const text = String(value);
    return text === '' ? null : text;
  }

  function promptOwnerTuple(payload) {
    const p = payload || {};
    return {
      sessionId: ownerValue(p.session_id),
      streamId: ownerValue(p.stream_id ?? p.streamId),
      runId: ownerValue(p.run_id ?? p.runId ?? p._gateway_run_id),
      mirrorToken: ownerValue(p.mirror_token ?? p.mirrorToken ?? p._gateway_mirror_token),
      executionGeneration: ownerValue(
        p.execution_generation ?? p.generation ?? p._gateway_execution_generation,
      ),
    };
  }

  function journalOwnerTuple(payload) {
    const p = payload || {};
    return {
      streamId: ownerValue(p.stream_id ?? p.streamId),
      runId: ownerValue(p.journal_run_id ?? p.local_run_id ?? p.run_id ?? p.runId),
      mirrorToken: ownerValue(
        p.journal_mirror_token ?? p.local_mirror_token ?? p.mirror_token ?? p.mirrorToken,
      ),
      executionGeneration: ownerValue(
        p.journal_execution_generation ?? p.local_execution_generation
          ?? p.execution_generation ?? p.generation,
      ),
    };
  }

  function sessionResumeOwner(payload) {
    const r = payload || {};
    const snapshot = r.runtime_journal_snapshot || {};
    const journal = r.runtime_journal || {};
    const scene = snapshot.anchor_activity_scene || {};
    const journalScene = journal.anchor_activity_scene || {};
    const sources = [
      r, journal, journal.identity, journalScene, journalScene.identity,
      snapshot, snapshot.identity, scene, scene.identity,
    ];
    const activeStreamId = ownerValue(r.active_stream_id);
    const sourceValue = (source, ...keys) => {
      if (!source || typeof source !== 'object') return null;
      for (const key of keys) {
        const value = ownerValue(source[key]);
        if (value != null) return value;
      }
      return null;
    };
    const compatible = source => {
      if (!source || typeof source !== 'object') return false;
      if (source === r) return true;
      const sourceStreamId = sourceValue(source, 'stream_id', 'streamId');
      const sourceRunId = sourceValue(source, 'run_id', 'runId');
      if (activeStreamId && sourceStreamId && sourceStreamId !== activeStreamId) return false;
      // A journal summary that exposes only run_id uses its run filename as the
      // stream identity. Never pair that older run with a newer active stream.
      if (activeStreamId && sourceRunId && !sourceStreamId && sourceRunId !== activeStreamId) return false;
      return true;
    };
    const matchingSources = sources.filter(compatible);
    const runSource = matchingSources.find(source => sourceValue(source, 'run_id', 'runId') != null);
    const runId = runSource ? sourceValue(runSource, 'run_id', 'runId') : null;
    const streamId = activeStreamId
      || matchingSources.map(source => sourceValue(source, 'stream_id', 'streamId')).find(Boolean)
      || (runId && !activeStreamId ? runId : null);
    const first = (...keys) => {
      for (const source of matchingSources) {
        const value = sourceValue(source, ...keys);
        if (value != null) return value;
      }
      return null;
    };
    return {
      session_id: ownerValue(r.session_id),
      stream_id: streamId,
      journal_run_id: runId,
      journal_mirror_token: first('mirror_token', 'mirrorToken'),
      journal_execution_generation: first('execution_generation', 'generation'),
    };
  }

  function promptOwnerMatches(payload) {
    const owner = promptOwnerTuple(payload);
    const streamScopedPrompt = payload && payload._gateway_stream_scoped_prompt === true;
    if (!owner.sessionId || owner.sessionId !== String(chat.sid || '')) return false;
    // Pinned local approval/clarify requests carry the active stream scope but
    // no gateway run owner.  Accept that exact bridge-marked shape without
    // inventing a run_id; all other prompts still require stream_id + run_id.
    if (owner.streamId == null || (!streamScopedPrompt && owner.runId == null)) return false;
    if (owner.streamId && (
      isRetiredStream(owner.streamId)
      || (chat.streamId && owner.streamId !== chat.streamId)
    )) return false;
    const current = {
      streamId: ownerValue(chat.streamId),
      runId: ownerValue(chat.runId),
      mirrorToken: ownerValue(chat.mirrorToken),
      executionGeneration: ownerValue(chat.executionGeneration),
    };
    if (current.streamId && owner.streamId && current.streamId !== owner.streamId) return false;
    if (current.runId && owner.runId && current.runId !== owner.runId) return false;
    for (const key of ['mirrorToken', 'executionGeneration']) {
      if (current[key] != null && owner[key] != null && owner[key] !== current[key]) return false;
    }
    return true;
  }

  function adoptPromptOwner(payload) {
    const owner = promptOwnerTuple(payload);
    if (owner.streamId && !chat.streamId) chat.streamId = owner.streamId;
    if (owner.runId != null) chat.runId = owner.runId;
    if (owner.mirrorToken != null) chat.mirrorToken = owner.mirrorToken;
    if (owner.executionGeneration != null) chat.executionGeneration = owner.executionGeneration;
  }

  function adoptJournalOwner(payload) {
    const owner = journalOwnerTuple(payload);
    if (owner.streamId && !chat.streamId) chat.streamId = owner.streamId;
    if (owner.runId != null) chat.journalRunId = owner.runId;
    if (owner.mirrorToken != null) chat.journalMirrorToken = owner.mirrorToken;
    if (owner.executionGeneration != null) chat.journalExecutionGeneration = owner.executionGeneration;
  }

  function retainPromptCorrelation(req) {
    if (!req || req.id == null || !chat || !(chat.pendingPromptRecoveries instanceof Map)) return;
    chat.pendingPromptRecoveries.set(String(req.id), {
      id: req.id,
      method: req.method,
      params: Object.assign({}, req.params || {}),
    });
  }

  function dropPromptCorrelation(id) {
    if (chat && chat.pendingPromptRecoveries instanceof Map) {
      chat.pendingPromptRecoveries.delete(String(id));
    }
  }

  function rejectStalePrompt(req, card) {
    gw.fail(req.id, -32001, '当前会话已切换，拒绝处理旧会话请求');
    retainPromptCorrelation(req);
    if (card) {
      card.dataset.submitting = '1';
      card.classList.add('submitting');
      card._promptRequest = req;
      addPromptRecoveryControl(req, card, true);
      card.querySelectorAll('button').forEach(button => {
        button.disabled = !button.classList.contains('prompt-recovery-retry');
      });
    }
    // The bridge must cancel the exact stale stream before it can resolve this
    // correlation. Keep the retryable record even when the error frame was
    // written successfully; cancellation may still be delivery-uncertain.
    return false;
  }

  const SESSION_BOUND_PROMPTS = new Set([
    'approval', 'clarify', 'secret', 'vault.unlock_prompt', 'vault.code', 'vault.save_login',
  ]);
  gw.requestHandler = req => {
    const p = req.params || {};
    if (SESSION_BOUND_PROMPTS.has(req.method)) {
      if (!promptOwnerMatches(p)) {
        rejectStalePrompt(req);
        return true;
      }
      adoptPromptOwner(p);
    }
    switch (req.method) {
      case 'approval':
        showApproval(req);
        return true;
      case 'clarify':
        showClarify(req);
        return true;
      case 'secret':
        showValuePrompt(req, '需要填写 ' + (p.env_var || '密钥'), p.prompt, true);
        return true;
      case 'vault.unlock_prompt':
        showValuePrompt(req, '解锁 ' + (p.display_name || p.backend || '密码库'), '', true);
        return true;
      case 'vault.code':
        showValuePrompt(req, '需要验证码', p.prompt || '', false);
        return true;
      case 'vault.save_login':
        gw.respond(req.id, { value: '' });
        return true;
      case 'sudo':
        addSystem('Android 上没有 sudo，已跳过需要管理员权限的命令。');
        gw.respond(req.id, { value: '' });
        return true;
      // Desktop-only bridges (terminal pane, preview pane, window capture, guided tour).
      case 'terminal.read':
      case 'preview.read':
      case 'window.read':
      case 'preview.act':
      case 'tour':
        gw.respond(req.id, { value: '' });
        return true;
      default:
        return false;
    }
  };

  // ───────────────────────────── sessions ─────────────────────────────

  let sessionOpenGeneration = 0;

  function rememberSession() {
    try {
      if (chat.storedId) localStorage.setItem(LAST_SESSION_KEY, chat.storedId);
      else localStorage.removeItem(LAST_SESSION_KEY);
    } catch (_) { /* storage may be unavailable */ }
  }

  function lastSession() {
    try { return localStorage.getItem(LAST_SESSION_KEY); } catch (_) { return null; }
  }

  function adoptSnapshot(r, fallbackStoredId) {
    const nextStoredId = r.stored_session_id || (r.info && r.info.stored_session_id)
      || fallbackStoredId || null;
    const sameSession = !!chat.storedId && chat.storedId === nextStoredId;
    chat.sid = r.session_id;
    chat.storedId = nextStoredId;
    if (Number.isFinite(Number(r.message_count))) chat.messageCount = Number(r.message_count);
    chat.info = Object.assign({}, r.info || {}, {
      workspace: r.workspace || (r.info && r.info.workspace) || null,
      profile: r.profile || (r.info && r.info.profile) || null,
    });
    if (!sameSession) {
      chat.retiredStreamId = null;
      chat.retiredStreamIds = new Set();
      chat.streamFenceGenerations = new Map();
      chat.recoveryGeneration = 0;
      chat.executionGeneration = null;
      chat.runId = null;
      chat.mirrorToken = null;
      chat.journalRunId = null;
      chat.journalMirrorToken = null;
      chat.journalExecutionGeneration = null;
      chat.compressionContinuationId = null;
    }
    setTitle((r.info && r.info.title) || '');
    rememberSession();
    updateSubtitle();
  }

  async function ensureSession() {
    if (chat.sid) return chat.sid;
    const generation = sessionOpenGeneration;
    const params = {};
    if (chat.previousSessionId) params.prev_session_id = chat.previousSessionId;
    if (chat.previousWorkspace) {
      params.workspace = chat.previousWorkspace;
      params.workspace_inherited_from_prev_session = true;
    }
    if (chat.previousProfile) params.profile = chat.previousProfile;
    const r = await gw.request('session.create', params, 60000);
    if (generation !== sessionOpenGeneration || chat.sid) {
      throw new Error('会话已经切换，草稿未发送');
    }
    adoptSnapshot(r);
    chat.previousSessionId = null;
    chat.previousWorkspace = null;
    chat.previousProfile = null;
    return chat.sid;
  }

  async function openSession(storedId, quiet, recoverStreamId, recoveryToken, expectedStreamId) {
    const generation = ++sessionOpenGeneration;
    const runningRevision = chat.runningRevision;
    const lifecycleStreamId = recoverStreamId || null;
    if (recoverStreamId && recoveryToken != null && recoveryToken !== recoverySerial) return true;
    try {
      const streamId = chat.storedId === storedId && !recoverStreamId ? chat.streamId : null;
      const received = streamId && gw.received.get(streamId);
      const promptRows = new Map();
      for (const [id, card] of asks.entries()) {
        if (card.dataset.sessionId !== String(storedId)) continue;
        promptRows.set(String(id), {
          id,
          kind: card.dataset.promptKind || '',
          run_id: card.dataset.runId || undefined,
          mirror_token: card.dataset.mirrorToken || undefined,
          stream_id: card.dataset.streamId || undefined,
          execution_generation: card.dataset.executionGeneration || undefined,
        });
      }
      if (chat.pendingPromptRecoveries instanceof Map) {
        for (const [id, req] of chat.pendingPromptRecoveries.entries()) {
          const params = req.params || {};
          if (String(params.session_id || '') !== String(storedId)) continue;
          if (promptRows.has(String(id))) continue;
          promptRows.set(String(id), {
            id: req.id,
            kind: req.method || '',
            run_id: params.run_id ?? params.runId,
            mirror_token: params.mirror_token ?? params.mirrorToken,
            stream_id: params.stream_id ?? params.streamId,
            execution_generation: params.execution_generation ?? params.generation,
          });
        }
      }
      const pendingPrompts = Array.from(promptRows.values());
      const r = await gw.request('session.resume', {
        session_id: storedId, stream_id: streamId,
        after_event_id: received && received.lastId,
        recover_stream_id: recoverStreamId || null,
        pending_prompts: pendingPrompts,
      }, 90000);
      if (generation !== sessionOpenGeneration) return true;
      // A quiet resume is a background reconciliation, not authority over a
      // turn that started while its GET was pending.  Compare the lifecycle
      // revision even when both the old and new snapshots have no stream id.
      if (quiet && chat.storedId === storedId && chat.runningRevision !== runningRevision) return true;
      if (recoverStreamId && recoveryToken != null && (
        recoveryToken !== recoverySerial || chat.storedId !== storedId
        || (chat.streamId && chat.streamId !== (expectedStreamId || recoverStreamId))
      )) return true;
      if (lifecycleStreamId && chat.storedId === storedId && chat.runningRevision !== runningRevision
          && chat.streamId !== lifecycleStreamId && r.active_stream_id === lifecycleStreamId) return true;
      // A completion/new turn observed during this GET is newer than its
      // captured active-stream snapshot. Do not resurrect that old lifecycle.
      if (streamId && chat.storedId === storedId && chat.runningRevision !== runningRevision
          && chat.streamId !== streamId && r.active_stream_id === streamId) return true;
      const preserveLive = streamId && received && r.active_stream_id === streamId;
      adoptSnapshot(r, storedId);
      const continuationSessionId = String(
        r.continuation_session_id
          || (r.runtime_journal_snapshot && r.runtime_journal_snapshot.continuation_session_id)
          || '',
      ).trim();
      if (continuationSessionId && continuationSessionId !== String(storedId)) {
        chat.compressionContinuationId = continuationSessionId;
      } else if (continuationSessionId === String(storedId)) {
        chat.compressionContinuationId = null;
      }
      const previousStreamId = chat.streamId;
      chat.streamId = r.active_stream_id || null;
      if (chat.streamId !== previousStreamId) {
        chat.executionGeneration = null;
        chat.runId = null;
        chat.mirrorToken = null;
        chat.journalRunId = null;
        chat.journalMirrorToken = null;
        chat.journalExecutionGeneration = null;
      }
      if (chat.streamId) {
        if (chat.retiredStreamIds instanceof Set) chat.retiredStreamIds.delete(chat.streamId);
        if (chat.streamFenceGenerations instanceof Map) chat.streamFenceGenerations.delete(chat.streamId);
        if (chat.retiredStreamId === chat.streamId) {
          const retained = chat.retiredStreamIds instanceof Set
            ? Array.from(chat.retiredStreamIds) : [];
          chat.retiredStreamId = retained.length ? retained[retained.length - 1] : null;
        }
        adoptJournalOwner(sessionResumeOwner(r));
      }
      if (!preserveLive) {
        const snapshot = r.runtime_journal_snapshot;
        const liveSnapshot = snapshot && snapshot.stream_id === chat.streamId ? snapshot : null;
        renderHistory(r.messages);
        if (r.pending_user_message) {
          const last = (r.messages || []).slice(-1)[0];
          if (!last || last.role !== 'user' || textOf(last.content || last.text) !== r.pending_user_message) addUser(r.pending_user_message);
        }
        if (liveSnapshot) {
          if (liveSnapshot.last_assistant_text) appendText(liveSnapshot.last_assistant_text);
          if (liveSnapshot.last_reasoning_text) appendReasoning(liveSnapshot.last_reasoning_text);
          const calls = Array.isArray(liveSnapshot.tool_calls) ? liveSnapshot.tool_calls : [];
          calls.forEach((call, index) => {
            if (!call || typeof call !== 'object') return;
            const tool = {tool_id: call.tid || call.id || call.tool_call_id || chat.streamId + ':tool:' + index,
              name: call.name || '工具', args: call.args, preview: call.preview || ''};
            onToolStart(tool);
            if (call.done) onToolComplete(Object.assign({}, tool, {
              summary: call.snippet || call.preview || '', result: {success: !call.is_error},
            }));
          });
        }
        if (chat.streamId) gw.resetStream(chat.streamId, liveSnapshot && liveSnapshot.last_event_id);
      }
      setRunning(!!r.running);
      for (const open of r.open_requests || []) {
        gw.requestHandler({ id: open.id, method: open.method, params: open.params || {} });
      }
      if (typeof restoreQueuedDraft === 'function') restoreQueuedDraft(r, storedId);
      if (typeof drainQueuedMessages === 'function') drainQueuedMessages();
      return true;
    } catch (e) {
      if (generation !== sessionOpenGeneration) return true;
      if (!quiet) toast('打开会话失败：' + e.message);
      return false;
    }
  }

  async function adoptCompressionContinuation(queueItem) {
    const nextSessionId = String(chat.compressionContinuationId || '').trim();
    if (!nextSessionId || nextSessionId === chat.sid) {
      chat.compressionContinuationId = null;
      return true;
    }
    const previousSessionId = chat.sid;
    const opened = await openSession(nextSessionId, true);
    if (!opened || chat.sid !== nextSessionId) return false;
    if (queueItem && queueItem.session_id === previousSessionId) {
      queueItem.session_id = nextSessionId;
    }
    chat.compressionContinuationId = null;
    return true;
  }

  const queuedDraftSaves = new Map();

  function persistQueuedDraft(sessionId, item, requireSuccess) {
    const sid = String(sessionId || '');
    if (!sid || typeof gw === 'undefined' || !gw.open) return Promise.resolve(false);
    const draft = item ? {
      session_id: sid,
      text: item.submitted_text || item.text,
      files: Array.isArray(item.attachments) ? item.attachments : [],
      goal_continuation_id: String(item.goal_continuation_id || ''),
      operation_token: String(item.operation_token || ''),
    } : {
      session_id: sid,
      text: '',
      files: [],
      goal_continuation_id: '',
      operation_token: '',
    };
    const previous = queuedDraftSaves.get(sid) || Promise.resolve();
    const next = previous.catch(() => {}).then(() => gw.request('session.draft.save', draft, 30000));
    const settled = next.catch(() => {});
    queuedDraftSaves.set(sid, settled);
    return requireSuccess ? next : settled;
  }

  function clearQueuedDraft(sessionId, operationToken, requireSuccess) {
    const sid = String(sessionId || '');
    const token = String(operationToken || '').trim();
    if (!sid || !token || typeof gw === 'undefined' || !gw.open) {
      return Promise.reject(new Error('精确草稿清理条件不足'));
    }
    const previous = queuedDraftSaves.get(sid) || Promise.resolve();
    const next = previous.catch(() => {}).then(() => gw.request('session.draft.clear', {
      session_id: sid,
      operation_token: token,
    }, 30000)).then(result => {
      if (!result || result.cleared !== true || result.cleanup_verified !== true) {
        throw new Error('草稿清理结果尚未确认');
      }
      return result;
    });
    const settled = next.catch(() => {});
    queuedDraftSaves.set(sid, settled);
    return requireSuccess ? next : settled;
  }

  function restoreQueuedDraft(result, storedId) {
    const draft = result && result.composer_draft;
    const text = String(draft && draft.text || '').trim();
    const continuationId = String(draft && draft.goal_continuation_id || '').trim();
    const operationToken = String(draft && (draft.operation_token || draft.operationToken) || '').trim();
    // A goal token is the server-side proof that this draft is an Android
    // continuation, and the operation token is the exact admission key used
    // to recover/cancel it. Pending-steer leftovers are restored from
    // localStorage; ordinary or tokenless drafts must never be auto-submitted.
    if (!operationToken) return;
    const sessionId = String(storedId || '');
    if (!sessionId) return;
    const attachments = Array.isArray(draft && draft.files)
      ? draft.files.filter(item => item && typeof item === 'object').map(item => Object.assign({}, item))
      : [];
    if (!text && !attachments.length) return;
    if (!continuationId && !attachments.length) return;
    const existing = chat.queuedMessages.find(item => item.operation_token === operationToken);
    if (existing) {
      // A server draft carrying the exact token proves this operation may have
      // crossed the gateway. Never relabel another row or merge by text; mark
      // only the exact-token row as uncertain.
      Object.assign(existing, {
        session_id: sessionId,
        submitted_text: text,
        attachments,
      });
      existing.delivery_uncertain = true;
      saveQueuedMessages(chat.queuedMessages);
      return;
    }
    const legacy = chat.queuedMessages.find(item => item.session_id === sessionId
      && !item.operation_token
      && item.text === text && item.goal_continuation_id === continuationId);
    if (legacy) {
      // This legacy row cannot be proven to be the server draft's operation.
      // Freeze it from automatic draining without changing its identity.
      legacy.delivery_uncertain = true;
      saveQueuedMessages(chat.queuedMessages);
    }
    chat.queuedMessages.push({
      session_id: sessionId,
      text,
      submitted_text: text,
      attachments,
      goal_continuation_id: continuationId,
      operation_token: operationToken,
      delivery_uncertain: true,
    });
    saveQueuedMessages(chat.queuedMessages);
    addSystem('已恢复待执行的目标继续消息。');
  }

  function queueNextTurn(text, options) {
    const value = String(text || '').trim();
    const opts = options || {};
    const sessionId = String(opts.session_id || chat.storedId || chat.sid || '');
    if (!value || !sessionId) return;
    const continuationId = String(opts.goal_continuation_id || '').trim();
    if (chat.queuedMessages.some(item => item.session_id === sessionId
        && item.text === value && item.goal_continuation_id === continuationId)) return;
    const item = {
      session_id: sessionId,
      text: value,
      goal_continuation_id: continuationId,
      operation_token: 'ui-' + (typeof newOperationNonce === 'function'
        ? newOperationNonce() : Date.now().toString(36) + '-' + Math.random().toString(36).slice(2)),
      delivery_uncertain: false,
    };
    chat.queuedMessages.push(item);
    saveQueuedMessages(chat.queuedMessages);
    persistQueuedDraft(sessionId, item);
    addSystem(continuationId ? '目标将继续执行：' + value : '已保存追加消息，将在当前任务结束后发送。');
    if (!chat.running && !chat.submitting) drainQueuedMessages();
  }

  async function drainQueuedMessages() {
    if (chat.queueDraining) {
      chat.queueDrainPending = String(chat.storedId || chat.sid || '');
      return;
    }
    if (chat.running || chat.submitting) return;
    const sessionId = String(chat.storedId || chat.sid || '');
    const itemIndex = chat.queuedMessages.findIndex(item => item.session_id === sessionId);
    const item = itemIndex >= 0 ? chat.queuedMessages[itemIndex] : null;
    if (!item) return;
    if (item.delivery_uncertain === true) {
      addSystem('有一条追加消息的提交结果尚未确认，已暂停自动重发；请确认服务端状态后再重新发送。');
      return;
    }
    chat.queueDraining = true;
    let accepted = false;
    let rotatedSession = false;
    try {
      accepted = await submit(item.text, {
        goal_continuation_id: item.goal_continuation_id,
        queueItem: item,
      });
      rotatedSession = item.session_id !== sessionId;
      const currentIndex = chat.queuedMessages.indexOf(item);
      if (accepted && currentIndex >= 0 && item.delivery_uncertain !== true) {
        chat.queuedMessages.splice(currentIndex, 1);
      }
      saveQueuedMessages(chat.queuedMessages);
      if (accepted) {
        const next = chat.queuedMessages.find(row => row.session_id === sessionId);
        persistQueuedDraft(sessionId, next);
      } else if (item.session_id !== sessionId) {
        persistQueuedDraft(item.session_id, item);
      }
    } finally {
      chat.queueDraining = false;
      const pendingSession = chat.queueDrainPending;
      chat.queueDrainPending = null;
      const newerSessionWaiting = pendingSession && pendingSession !== item.session_id
        && pendingSession === String(chat.storedId || chat.sid || '');
      if ((accepted || newerSessionWaiting) && !chat.running && !chat.submitting) {
        if (typeof setTimeout === 'function') setTimeout(() => drainQueuedMessages(), 0);
      } else if (rotatedSession && chat.storedId === item.session_id && !chat.running && !chat.submitting
          && (item._rotationRetryCount || 0) < 1) {
        item._rotationRetryCount = (item._rotationRetryCount || 0) + 1;
        if (typeof setTimeout === 'function') setTimeout(() => drainQueuedMessages(), 0);
      }
    }
  }

  function newChat(focus) {
    invalidateSubmission();
    chat.previousSessionId = chat.storedId || chat.sid || null;
    chat.previousWorkspace = chat.info && chat.info.workspace || null;
    chat.previousProfile = chat.info && chat.info.profile || null;
    sessionOpenGeneration += 1;
    chat.sid = null;
    chat.storedId = null;
    chat.streamId = null;
    chat.retiredStreamId = null;
    chat.retiredStreamIds = new Set();
    chat.streamFenceGenerations = new Map();
    chat.recoveryGeneration = 0;
    chat.executionGeneration = null;
    chat.runId = null;
    chat.mirrorToken = null;
    chat.journalRunId = null;
    chat.journalMirrorToken = null;
    chat.journalExecutionGeneration = null;
    chat.compressionContinuationId = null;
    chat.info = null;
    setTitle('');
    rememberSession();
    clearMessages();
    setRunning(false);
    closeDrawer();
    if (focus) ui.input.focus();
  }

  async function loadSessions() {
    const list = $('#session-list');
    if (!gw.open) {
      list.innerHTML = '';
      list.appendChild(el('div', 'sess-empty', 'Hermes 未连接'));
      return;
    }
    try {
      const r = await gw.request('session.list', { limit: 80 }, 20000);
      list.innerHTML = '';
      const rows = (r && r.sessions) || [];
      if (!rows.length) list.appendChild(el('div', 'sess-empty', '还没有会话'));
      for (const row of rows) {
        const b = el('button', 'sess' + (row.id === chat.storedId ? ' active' : ''));
        b.type = 'button';
        b.appendChild(el('div', 'st', row.title || row.preview || '未命名会话'));
        b.appendChild(el('div', 'sp', [relTime(row.last_active || row.started_at), row.title ? row.preview : ''].filter(Boolean).join(' · ')));
        b.onclick = async () => {
          closeDrawer();
          invalidateSubmission();
          await openSession(row.id);
        };
        list.appendChild(b);
      }
    } catch (e) {
      list.innerHTML = '';
      list.appendChild(el('div', 'sess-empty', '加载失败：' + e.message));
    }
  }

  function openDrawer() {
    $('#drawer').hidden = false;
    loadSessions();
  }

  function closeDrawer() {
    $('#drawer').hidden = true;
  }

  // ───────────────────────────── composer ─────────────────────────────

  function renderAttachments() {
    ui.attachments.innerHTML = '';
    chat.attachments.forEach((file, i) => {
      const chip = el('div', 'chip');
      chip.appendChild(el('span', null, file.name));
      const x = el('button', null, '×');
      x.type = 'button';
      x.onclick = () => {
        chat.attachments.splice(i, 1);
        renderAttachments();
        updateSendButton();
      };
      chip.appendChild(x);
      ui.attachments.appendChild(chip);
    });
  }

  async function uploadAttachments(sid, files, operationToken, preparedRows) {
    const refs = [];
    const attachments = [];
    const rows = Array.isArray(preparedRows) ? preparedRows : await prepareAttachmentRows(sid, files, operationToken);
    await gw.request('attachment.preflight', {
      session_id: sid,
      operation_token: operationToken,
      attachments: rows.map(row => row.envelope),
    }, 30000);
    for (const row of rows) {
      const file = row.file;
      const data = row.data;
      const envelope = row.envelope;
      const type = file.type || '';
      let uploaded;
      if (type.startsWith('image/')) {
        uploaded = await gw.request('image.attach_bytes', {
          session_id: sid, operation_token: operationToken,
          content_base64: data.base64, filename: file.name, mime: type,
        }, 60000);
      } else if (type === 'application/pdf' || /\.pdf$/i.test(file.name)) {
        uploaded = await gw.request('pdf.attach', {
          session_id: sid, operation_token: operationToken,
          content_base64: data.base64, filename: file.name, mime: type || 'application/pdf',
        }, 120000);
      } else {
        uploaded = await gw.request('file.attach', {
          session_id: sid, operation_token: operationToken,
          data_url: data.dataUrl, name: file.name, mime: type,
        }, 60000);
      }
      if (!uploaded || typeof uploaded !== 'object'
          || uploaded.schema_version !== 1
          || uploaded.session_id !== envelope.session_id
          || uploaded.operation_token !== envelope.operation_token
          || uploaded.attachment_id !== envelope.attachment_id
          || uploaded.sha256 !== envelope.sha256
          || uploaded.size !== envelope.size) {
        throw new Error('服务端未返回可验证的附件信封');
      }
      const attachment = Object.assign({name: file.name}, envelope, uploaded);
      delete attachment.upload;
      attachments.push(attachment);
      if (uploaded.ref_text) refs.push(uploaded.ref_text);
    }
    return { refs, attachments };
  }

  function queueUncertainSubmission(
    sessionId, text, goalContinuationId, operationToken, submittedText, attachments,
  ) {
    const sid = String(sessionId || '').trim();
    const value = String(text || '').trim();
    const exactText = String(submittedText || value).trim();
    const queuedText = value || exactText;
    if (!sid || (!exactText && (!Array.isArray(attachments) || !attachments.length))) return null;
    if (!Array.isArray(chat.queuedMessages)) chat.queuedMessages = [];
    const token = String(operationToken || '').trim() || ('ui-' + (
      typeof newOperationNonce === 'function'
        ? newOperationNonce() : Date.now().toString(36) + '-' + Math.random().toString(36).slice(2)
    ));
    let item = chat.queuedMessages.find(row => row.operation_token === token);
    // A legacy tokenless row cannot be proven to be this admission. Keep it
    // uncertain without relabelling its identity or payload, then create a
    // separate custody row for the current token.
    chat.queuedMessages.forEach(row => {
      if (row.session_id === sid && !row.operation_token && row.text === queuedText
          && row.goal_continuation_id === String(goalContinuationId || '').trim()) {
        row.delivery_uncertain = true;
      }
    });
    if (!item) {
      item = {
        session_id: sid,
        text: queuedText,
        submitted_text: exactText,
        attachments: Array.isArray(attachments)
          ? attachments.map(entry => Object.assign({}, entry)) : [],
        goal_continuation_id: String(goalContinuationId || '').trim(),
        operation_token: token,
        delivery_uncertain: true,
      };
      chat.queuedMessages.push(item);
    } else {
      item.operation_token = item.operation_token || token;
      item.submitted_text = exactText || item.submitted_text || item.text;
      if (Array.isArray(attachments)) {
        item.attachments = attachments.map(entry => Object.assign({}, entry));
      }
      item.delivery_uncertain = true;
    }
    if (typeof saveQueuedMessages === 'function') saveQueuedMessages(chat.queuedMessages);
    if (typeof persistQueuedDraft === 'function') persistQueuedDraft(sid, item);
    return item;
  }

  function retryUncertainQueuedMessage(item) {
    if (!item || item.delivery_uncertain !== true) return;
    item.delivery_uncertain = false;
    if (typeof saveQueuedMessages === 'function') saveQueuedMessages(chat.queuedMessages);
    if (typeof persistQueuedDraft === 'function') persistQueuedDraft(item.session_id, item);
    if (typeof drainQueuedMessages === 'function' && !chat.running && !chat.submitting) {
      drainQueuedMessages();
    }
  }

  function showUncertainSubmission(item) {
    const card = addError('提交结果尚未确认，已保存未决操作；请先恢复会话，或显式重试。');
    if (!card || typeof el !== 'function' || typeof card.appendChild !== 'function') return;
    const retry = el('button', null, '显式重试未确认提交');
    retry.type = 'button';
    retry.onclick = () => {
      retry.disabled = true;
      retryUncertainQueuedMessage(item);
    };
    card.appendChild(retry);
  }

  async function submit(textOverride, options) {
    if (chat.submitting) return false;
    const submitOptions = options || {};
    const goalContinuationId = String(submitOptions.goal_continuation_id || '');
    const queueItem = submitOptions.queueItem || null;
    const requestedText = (textOverride != null ? textOverride : ui.input.value).trim();
    const text = queueItem && queueItem.submitted_text
      ? String(queueItem.submitted_text).trim() : requestedText;
    const unresolved = !queueItem && requestedText && Array.isArray(chat.queuedMessages)
      ? chat.queuedMessages.find(item => item.session_id === String(chat.storedId || chat.sid || '')
        && item.text === requestedText && item.goal_continuation_id === goalContinuationId
        && item.delivery_uncertain === true)
      : null;
    if (unresolved) {
      addError('已有一条相同消息的提交结果尚未确认；请先恢复会话或显式重试。');
      return false;
    }
    const inputSnapshot = ui.input.value;
    const files = queueItem ? [] : chat.attachments.slice();
    const savedAttachments = queueItem && Array.isArray(queueItem.attachments)
      ? queueItem.attachments.map(entry => Object.assign({}, entry)) : [];
    const hasAttachmentSubmission = files.length > 0 || savedAttachments.length > 0;
    if (!text && !files.length && !savedAttachments.length) {
      if (chat.running && chat.sid) {
        const interruptSession = chat.sid;
        const interruptStream = chat.streamId;
        const interruptView = sessionOpenGeneration;
        const interruptRevision = chat.runningRevision;
        const ownsInterrupt = () => chat.sid === interruptSession && chat.streamId === interruptStream
          && sessionOpenGeneration === interruptView && chat.runningRevision === interruptRevision;
        try {
          const result = await gw.request('session.interrupt', {
            session_id: interruptSession, stream_id: interruptStream,
          }, 15000);
          if (!ownsInterrupt()) return false;
          if (result && result.cancelled === true) {
            retireStream(result.stream_id || interruptStream);
            setRunning(false);
            addSystem('已停止当前任务。');
          } else if (result && result.delivery_uncertain) {
            const streamId = result.stream_id || interruptStream;
            setRunning(true);
            addError('停止结果尚未确认，正在恢复会话记录。');
            if (streamId) recoverSessionFromStream(streamId);
          } else if (result && result.status === 'no_active_stream') {
            retireStream(result.stream_id || interruptStream);
            setRunning(false);
            addSystem('当前任务已经结束。');
          } else {
            setRunning(true);
            addError('无法确认停止结果，正在恢复当前会话。');
            if (interruptStream) recoverSessionFromStream(interruptStream);
          }
        } catch (e) {
          if (!ownsInterrupt()) return false;
          const data = e.data || {};
          const streamId = data.active_stream_id || data.stream_id || interruptStream;
          setRunning(true);
          addError('停止结果尚未确认，正在恢复会话记录。');
          if (streamId) recoverSessionFromStream(streamId);
        }
      }
      return false;
    }
    if (!gw.open) {
      toast('Hermes 还没有连接');
      return false;
    }
    const submissionToken = ++chat.submissionToken;
    let submissionGeneration = sessionOpenGeneration;
    chat.activeSubmissionToken = submissionToken;
    chat.submitting = true;
    updateSendButton();
    const shown = files.length ? (text + (text ? '\n' : '') + files.map(f => '📎 ' + f.name).join('\n'))
      : (savedAttachments.length ? (text || savedAttachments.map(f => '📎 ' + (f.filename || f.name || '附件')).join('\n')) : text);
    let userMessage = null;
    let wasRunning = chat.running;
    let sid = chat.sid;
    let optimisticRevision = null;
    let accepted = false;
    let localJobId = '';
    let operationToken = String(queueItem && queueItem.operation_token || '').trim()
      || ('ui-' + (typeof newOperationNonce === 'function'
        ? newOperationNonce() : Date.now().toString(36) + '-' + Math.random().toString(36).slice(2)));
    let promptAttempted = false;
    let activationUncertain = false;
    let submittedText = text;
    let submittedAttachments = savedAttachments;
    const ownsSubmission = () => chat.activeSubmissionToken === submissionToken && chat.sid === sid;
    const discardLocalTracking = async () => {
      if (!localJobId) return;
      try { await native('cancelAgentJob', localJobId); } catch (_) { /* do not mask the real result */ }
      localJobId = '';
    };
    try {
      const adopted = await adoptCompressionContinuation(queueItem);
      if (chat.activeSubmissionToken !== submissionToken) throw new Error('会话已经切换，草稿未发送');
      sid = chat.sid;
      submissionGeneration = sessionOpenGeneration;
      if (!adopted) {
        throw new Error('上下文压缩后的继续会话未能打开，草稿已保留');
      }
      sid = await ensureSession();
      const preparedRows = !queueItem && files.length
        ? await prepareAttachmentRows(sid, files, operationToken) : [];
      if (preparedRows.length) {
        submittedAttachments = preparedRows.map(row => Object.assign({}, row.envelope));
      }
      if (!queueItem && preparedRows.length) {
        await persistQueuedDraft(sid, {
          submitted_text: text,
          text,
          attachments: preparedRows.map(row => row.envelope),
          goal_continuation_id: goalContinuationId,
          operation_token: operationToken,
        }, true);
      }
      if (queueItem && hasAttachmentSubmission && !text) {
        await persistQueuedDraft(sid, {
          submitted_text: text,
          text,
          attachments: savedAttachments,
          goal_continuation_id: goalContinuationId,
          operation_token: operationToken,
        }, true);
      }
      const upload = queueItem
        ? { refs: [], attachments: savedAttachments }
        : files.length ? await uploadAttachments(sid, files, operationToken, preparedRows) : { refs: [], attachments: [] };
      if (!ownsSubmission()) throw new Error('会话已经切换，草稿未发送');
      const savedRefs = savedAttachments.map(entry => entry && entry.ref_text).filter(Boolean);
      const finalText = queueItem && !queueItem.submitted_text
        ? [text].concat(savedRefs).filter(Boolean).join('\n\n') || '请查看附件'
        : [text].concat(upload.refs).filter(Boolean).join('\n\n') || '请查看附件';
      submittedText = finalText;
      submittedAttachments = upload.attachments;
      userMessage = addUser(shown);
      wasRunning = chat.running;
      setRunning(true);
      optimisticRevision = chat.runningRevision;
      if (!operationToken) operationToken = 'ui-' + (typeof newOperationNonce === 'function'
        ? newOperationNonce() : Date.now().toString(36) + '-' + Math.random().toString(36).slice(2));
      if (queueItem && queueItem.operation_token !== operationToken) {
        // Every admission path must persist the exact token on the caller's queue
        // row: recovery, cancellation and custody matching all key on it, and a
        // row without one cannot be matched back to this admitted turn.
        Object.assign(queueItem, { operation_token: operationToken });
        saveQueuedMessages(chat.queuedMessages);
      }
      if (typeof bridge !== 'undefined' && bridge) {
        let registered = await native('registerAgentJob', sid, finalText, goalContinuationId, operationToken);
        if (typeof registered !== 'string' || !registered) {
          // The native call may have timed out after durable registration. Read
          // back by operation token before retrying; neither path creates a new
          // job for the same caller operation.
          registered = await native('reconcileAgentJob', operationToken);
        }
        if (typeof registered !== 'string' || !registered) {
          registered = await native('registerAgentJob', sid, finalText, goalContinuationId, operationToken);
        }
        if (typeof registered !== 'string' || !registered) {
          registered = await native('reconcileAgentJob', operationToken);
        }
        localJobId = typeof registered === 'string' ? registered : '';
        if (!localJobId) throw new Error('后台任务未能登记，草稿已保留');
        if (!ownsSubmission()) throw new Error('会话已经切换，草稿未发送');
        let activated = await native('activateAgentJob', localJobId);
        if (activated !== true) activated = await native('activateAgentJob', localJobId);
        if (activated !== true) {
          activationUncertain = true;
          throw new Error('后台任务激活结果尚未确认');
        }
        // Persist the exact native admission token before the prompt crosses
        // the gateway. The pinned start/steer APIs intentionally do not carry
        // this Android-local field; recovery must find it in the server draft.
        await persistQueuedDraft(sid, {
          submitted_text: finalText,
          text: finalText,
          attachments: upload.attachments,
          goal_continuation_id: goalContinuationId,
          operation_token: operationToken,
        }, true);
      } else {
        await persistQueuedDraft(sid, {
          submitted_text: finalText,
          text: finalText,
          attachments: upload.attachments,
          goal_continuation_id: goalContinuationId,
          operation_token: operationToken,
        }, true);
      }
      if (!ownsSubmission()) throw new Error('会话已经切换，草稿未发送');
      const request = {
        session_id: sid,
        text: finalText,
      };
      request.goal_continuation_id = goalContinuationId || '';
      request.operation_token = operationToken;
      if (upload.attachments.length) request.attachments = upload.attachments;
      promptAttempted = true;
      const r = await gw.request('prompt.submit', request, 60000);
      const responseUncertain = r && (r.delivery_uncertain === true || r.recovered === true);
      if (!r || !['streaming', 'steered', 'redirected', 'queued'].includes(r.status)) throw new Error('服务端未确认接收消息，草稿已保留：' + (r && r.status ? r.status : 'unknown'));
      if (queueItem && responseUncertain) {
        queueItem.delivery_uncertain = true;
        saveQueuedMessages(chat.queuedMessages);
      }
      const sameSession = ownsSubmission();
      if (sameSession) {
        if (textOverride == null && ui.input.value === inputSnapshot) ui.input.value = '';
        chat.attachments = chat.attachments.filter(file => !files.includes(file));
        renderAttachments();
        autosize();
        const responseOperationToken = typeof r.operation_token === 'string'
          ? r.operation_token.trim()
          : (typeof r.operationToken === 'string' ? r.operationToken.trim() : '');
        const exactResponseToken = !!operationToken && responseOperationToken === operationToken;
        const admittedStream = r && typeof r.stream_id === 'string' && !!r.stream_id.trim();
        if (exactResponseToken && admittedStream && chat.runningRevision === optimisticRevision) {
          if (chat.retiredStreamIds instanceof Set) chat.retiredStreamIds.delete(r.stream_id);
          if (chat.streamFenceGenerations instanceof Map) chat.streamFenceGenerations.delete(r.stream_id);
          if (chat.retiredStreamId === r.stream_id) chat.retiredStreamId = null;
          if (chat.streamId !== r.stream_id) {
            chat.runId = null;
            chat.mirrorToken = null;
            chat.executionGeneration = null;
            chat.journalRunId = null;
            chat.journalMirrorToken = null;
            chat.journalExecutionGeneration = null;
          }
          chat.streamId = r.stream_id;
          if (typeof adoptJournalOwner === 'function') {
            adoptJournalOwner(Object.assign({}, r, {session_id: sid, stream_id: r.stream_id}));
          }
        }
        if (r.delivery_uncertain || r.recovered) addSystem('发送结果曾短暂失去确认，已重新连接当前任务；未自动重复发送。');
        if (r && r.status === 'queued') addSystem('已加入队列，当前回复结束后处理');
        else if (r && (r.status === 'steered' || r.status === 'redirected')) addSystem('已把新消息交给正在运行的任务');
      }
      if (localJobId) {
        const streamId = r && (r.stream_id || r.streamId || (r.stream && (r.stream.id || r.stream.stream_id)));
        let bound = false;
        try {
          const responseOperationToken = typeof r.operation_token === 'string'
            ? r.operation_token.trim()
            : (typeof r.operationToken === 'string' ? r.operationToken.trim() : '');
          const exactSubmissionToken = !!operationToken && responseOperationToken === operationToken;
          if (!exactSubmissionToken) {
            // A stream/run match without this submission's durable admission
            // token may belong to a later identical turn. Keep native custody
            // for recovery; never bind or cancel the session's active stream.
            bound = null;
          } else if (r.delivery_uncertain || r.recovered) {
            // The remote turn may already exist, but its admission reply is
            // not authoritative. Keep the durable UI handoff for journal
            // reconciliation instead of cancelling it on a false negative.
            bound = null;
          } else {
            const journalRunId = r.journal_run_id ?? r.local_run_id ?? r.run_id ?? r.runId ?? '';
            const ownerTupleReady = typeof journalRunId === 'string' && !!journalRunId.trim();
            if (r.status === 'streaming' && typeof streamId === 'string' && !!streamId.trim() && !ownerTupleReady) {
              // stream_id alone is not a safe local journal owner tuple. The
              // bridge fills the journal owner from stream status; until then
              // the admitted remote turn retains durable custody.
              bound = null;
            } else {
              bound = r.status === 'streaming'
                ? (typeof streamId === 'string' && !!streamId.trim()
                  ? await native('bindAgentJob', localJobId, streamId,
                      journalRunId,
                      r.journal_mirror_token ?? r.local_mirror_token
                        ?? r.mirror_token ?? r.mirrorToken ?? '',
                      r.journal_execution_generation ?? r.local_execution_generation
                        ?? r.execution_generation ?? r.generation ?? '')
                  : null)
                : null;
            }
          }
        } catch (_) {
          bound = null;
        }
        if (bound === true) {
          let cleanupVerified = false;
          try {
            await clearQueuedDraft(sid, operationToken, true);
            cleanupVerified = true;
          } catch (_) {
            // The remote turn is already bound, but deleting the matching
            // server draft was not confirmed. Preserve custody and block
            // automatic restoration/submission instead of retrying the turn.
            const unresolvedItem = queueItem || queueUncertainSubmission(
              sid,
              requestedText,
              goalContinuationId,
              operationToken,
              submittedText,
              submittedAttachments,
            );
            if (unresolvedItem) {
              unresolvedItem.delivery_uncertain = true;
              unresolvedItem.draft_cleanup_unconfirmed = true;
              saveQueuedMessages(chat.queuedMessages);
            }
            if (ownsSubmission()) addSystem('本次后台关联已建立，但对应草稿清理结果尚未确认；已暂停自动重发');
          }
          if (cleanupVerified && queueItem) queueItem.draft_cleanup_verified = true;
          if (cleanupVerified) accepted = true;
          if (cleanupVerified && ownsSubmission()) addSystem('已建立本次提交的持久后台关联');
          localJobId = '';
        } else if (bound !== false) {
          // A timed-out native reply may already have bound this admitted turn.
          // Preserve a durable uncertain queue item even when this was an
          // immediate (non-queued) submission; otherwise the server draft can
          // be restored and submitted a second time after a reload.
          const unresolvedItem = queueItem || (typeof queueUncertainSubmission === 'function'
            ? queueUncertainSubmission(
              sid,
              requestedText,
              goalContinuationId,
              operationToken,
              submittedText,
              submittedAttachments,
            ) : null);
          if (unresolvedItem) {
            unresolvedItem.delivery_uncertain = true;
            saveQueuedMessages(chat.queuedMessages);
            if (typeof persistQueuedDraft === 'function') {
              persistQueuedDraft(sid, unresolvedItem);
            }
          }
          if (ownsSubmission()) addSystem('消息已提交，后台关联结果尚未确认；不会自动重复发送或取消任务');
          localJobId = '';
        } else {
          const unresolvedItem = queueItem || (typeof queueUncertainSubmission === 'function'
            ? queueUncertainSubmission(
              sid,
              requestedText,
              goalContinuationId,
              operationToken,
              submittedText,
              submittedAttachments,
            ) : null);
          if (unresolvedItem) {
            unresolvedItem.delivery_uncertain = true;
            saveQueuedMessages(chat.queuedMessages);
            if (typeof persistQueuedDraft === 'function') {
              persistQueuedDraft(sid, unresolvedItem);
            }
          }
          if (ownsSubmission()) addSystem('消息已提交，但服务端未返回可持久关联的 stream；已保存未决操作，不会自动重复发送或取消任务');
          localJobId = '';
        }
      } else {
        // No native handoff remains to bind, so admission itself owns exact
        // draft cleanup. Uncertain admission must retain local custody for
        // reconciliation instead of clearing the only retry record.
        if (responseUncertain) {
          const unresolvedItem = queueUncertainSubmission(
            sid,
            requestedText,
            goalContinuationId,
            operationToken,
            submittedText,
            submittedAttachments,
          );
          if (unresolvedItem) {
            unresolvedItem.delivery_uncertain = true;
            saveQueuedMessages(chat.queuedMessages);
          }
          if (ownsSubmission()) addSystem('本次提交结果尚未确认；已暂停自动重发并保留精确操作记录');
        } else {
          try {
            await clearQueuedDraft(sid, operationToken, true);
            accepted = true;
          } catch (_) {
            const unresolvedItem = typeof queueUncertainSubmission === 'function'
              ? queueUncertainSubmission(
                sid,
                requestedText,
                goalContinuationId,
                operationToken,
                submittedText,
                submittedAttachments,
              ) : null;
            if (unresolvedItem) {
              unresolvedItem.draft_cleanup_unconfirmed = true;
              saveQueuedMessages(chat.queuedMessages);
            }
            if (ownsSubmission()) addSystem('本次提交已接收，但对应草稿清理结果尚未确认；已暂停自动重发');
          }
        }
      }
    } catch (e) {
      const data = e.data || {};
      let reconciledJobId = '';
      if (operationToken) {
        try {
          const value = await native('reconcileAgentJob', operationToken);
          if (typeof value === 'string') reconciledJobId = value;
        } catch (_) { /* reconciliation is best effort */ }
      }
      const uncertain = activationUncertain || data.delivery_uncertain === true
        || (!promptAttempted && !!reconciledJobId);
      if (reconciledJobId) localJobId = reconciledJobId;
      if (!uncertain) await discardLocalTracking();
      else localJobId = '';
      if (userMessage) userMessage.remove();
      if (chat.activeSubmissionToken === submissionToken && submissionGeneration === sessionOpenGeneration
          && chat.sid === sid) {
        const data = e.data || {};
        if (optimisticRevision !== null && chat.runningRevision === optimisticRevision) setRunning(wasRunning || !!data.active_stream_id || !!data.delivery_uncertain);
        if (data.continuation_session_id) {
          const nextSessionId = String(data.continuation_session_id);
          const opened = await openSession(nextSessionId);
          if (opened && queueItem && chat.storedId === nextSessionId) {
            queueItem.session_id = nextSessionId;
            saveQueuedMessages(chat.queuedMessages);
          }
        }
        if (uncertain) {
          const activeStream = data.active_stream_id || data.stream_id;
          if (activeStream) recoverSessionFromStream(activeStream);
          else if (sid) openSession(sid, true);
        }
        if (!uncertain) addError('发送失败，草稿已保留：' + e.message);
      }
      if (uncertain) {
        let unresolvedItem = queueItem;
        if (unresolvedItem) {
          unresolvedItem.delivery_uncertain = true;
          unresolvedItem.submitted_text = submittedText || unresolvedItem.submitted_text || unresolvedItem.text;
          unresolvedItem.attachments = Array.isArray(submittedAttachments)
            ? submittedAttachments.map(entry => Object.assign({}, entry)) : [];
          saveQueuedMessages(chat.queuedMessages);
          persistQueuedDraft(unresolvedItem.session_id, unresolvedItem);
        } else {
          unresolvedItem = queueUncertainSubmission(
            sid, requestedText, goalContinuationId, operationToken,
            submittedText, submittedAttachments,
          );
        }
        if (ownsSubmission() && unresolvedItem) showUncertainSubmission(unresolvedItem);
      }
    } finally {
      if (chat.activeSubmissionToken === submissionToken) {
        chat.submitting = false;
        chat.activeSubmissionToken = 0;
        updateSendButton();
      }
    }
    return accepted;
  }

  function autosize() {
    ui.input.style.height = 'auto';
    ui.input.style.height = Math.min(ui.input.scrollHeight, window.innerHeight * 0.4) + 'px';
    updateSendButton();
  }

  $('#composer').addEventListener('submit', ev => {
    ev.preventDefault();
    submit();
  });
  ui.input.addEventListener('input', autosize);
  ui.input.addEventListener('focus', () => document.body.classList.add('typing'));
  ui.input.addEventListener('blur', () => setTimeout(() => document.body.classList.remove('typing'), 150));
  $('#btn-attach').onclick = () => ui.file.click();
  ui.file.addEventListener('change', () => {
    for (const f of Array.from(ui.file.files || [])) {
      if (f.size > 19 * 1024 * 1024) { toast(f.name + ' 超过 19 MB'); continue; }
      chat.attachments.push(f);
    }
    ui.file.value = '';
    renderAttachments();
    updateSendButton();
  });
  document.querySelectorAll('#empty [data-prompt]').forEach(b => {
    b.addEventListener('click', () => submit(b.getAttribute('data-prompt')));
  });
  ui.messages.addEventListener('click', ev => {
    const btn = ev.target.closest && ev.target.closest('.code .copy');
    if (btn) {
      const code = btn.closest('.code').querySelector('code');
      copy(code ? code.textContent : '');
    }
  });

  // ───────────────────────────── connection management ─────────────────────────────

  let reconnectTimer = null;
  let reconnectDelay = 800;
  let connectedToken = '';
  let setupChecked = false;
  let providerAuthRequired = false;

  function scheduleReconnect() {
    if (reconnectTimer) return;
    reconnectTimer = setTimeout(() => {
      reconnectTimer = null;
      ensureConnected();
    }, reconnectDelay);
    reconnectDelay = Math.min(reconnectDelay * 2, 8000);
  }

  async function ensureConnected() {
    if (status.phase !== 'running' || !status.token) return;
    if (gw.open && connectedToken === status.token) return;
    if (gw.state === 'connecting') return;
    if (gw.open) gw.close();
    const url = 'ws://hermes.localhost:' + status.port + '/api/ws';
    try {
      await gw.connect(url);
      connectedToken = status.token;
      reconnectDelay = 800;
      await onConnected();
    } catch (e) {
      console.warn('gateway connect failed', e);
      scheduleReconnect();
    }
  }

  async function onConnected() {
    console.log('HERMES_GATEWAY_CONNECTED');
    updateSubtitle();
    updateSendButton();
    const target = chat.storedId || lastSession();
    if (target) {
      const ok = await openSession(target, true);
      if (!ok) newChat(false);
    }
    if (!setupChecked) {
      setupChecked = true;
      checkSetup();
      syncConsoleTheme(false);
    }
  }

  // ── themes ──
  // Keep the embedded console on a supported upstream skin with a similar
  // visual temperature.  The pinned WebUI persists appearance through
  // /api/settings; it does not expose the old dashboard theme routes.
  const THEME_KEY = 'hermes.android.theme';
  const THEMES = ['sage', 'clay', 'lavender'];
  const CONSOLE_SKINS = { sage: 'verdigris', clay: 'sienna', lavender: 'catppuccin' };

  function currentTheme() {
    try {
      const t = localStorage.getItem(THEME_KEY);
      return THEMES.includes(t) ? t : 'sage';
    } catch (_) { return 'sage'; }
  }

  function renderThemePicker() {
    const t = currentTheme();
    document.querySelectorAll('#themes .theme-opt').forEach(b => b.classList.toggle('active', b.dataset.theme === t));
  }

  function applyTheme(t) {
    document.documentElement.dataset.theme = t;
    try { localStorage.setItem(THEME_KEY, t); } catch (_) { /* ignore */ }
    renderThemePicker();
    syncConsoleTheme(true);
  }

  async function syncConsoleTheme(force) {
    if (status.phase !== 'running' || !status.token) return;
    const want = CONSOLE_SKINS[currentTheme()];
    const base = 'http://hermes.localhost:' + status.port;
    try {
      const page = await fetch(base + '/', { mode: 'cors', credentials: 'include' });
      const html = await page.text();
      const csrfMatch = html.match(/csrfToken\s*:\s*["']([^"']+)["']/);
      const csrf = csrfMatch ? csrfMatch[1] : '';
      const headers = { 'X-Hermes-Session-Token': status.token };
      if (csrf) headers['X-Hermes-CSRF-Token'] = csrf;
      const r = await fetch(base + '/api/settings', { headers, mode: 'cors', credentials: 'include' });
      if (!r.ok) return;
      const data = await r.json();
      const active = data.skin || 'default';
      const ours = active === 'default' || Object.values(CONSOLE_SKINS).includes(active);
      if (active === want || (!ours && !force)) return;
      const put = await fetch(base + '/api/settings', {
        method: 'POST',
        headers: Object.assign({ 'Content-Type': 'application/json' }, headers),
        body: JSON.stringify({ skin: want }),
        mode: 'cors',
        credentials: 'include',
      });
      if (put.ok) {
        const saved = await put.json().catch(() => ({}));
        if (saved.skin && saved.skin !== want) return;
        localStorage.setItem('hermes-dashboard-theme', want);
        const frame = $('#console-frame');
        if (frame.getAttribute('src')) {
          if (frame.contentWindow) {
            frame.contentWindow.postMessage({
              type: 'hermes-dashboard-reload',
              path: dashboardReportedPath || pendingConsolePath || null,
            },
              'http://hermes.localhost:' + status.port);
          } else {
            frame.setAttribute('src', frame.getAttribute('src'));
          }
        }
      }
    } catch (_) { /* not critical */ }
  }

  document.querySelectorAll('#themes .theme-opt').forEach(b => {
    b.addEventListener('click', () => applyTheme(b.dataset.theme));
  });
  renderThemePicker();

  function showSetupBanner(heading, detail) {
    ui.banner.innerHTML = '';
    const text = el('div', 'banner-text');
    text.appendChild(el('strong', null, heading));
    text.appendChild(el('span', null, detail));
    ui.banner.appendChild(text);
    const go = el('button', 'primary', '去配置');
    go.type = 'button';
    go.onclick = () => { showView('console', '/?panel=settings'); ui.banner.hidden = true; };
    ui.banner.appendChild(go);
    const x = el('button', 'banner-close', '×');
    x.type = 'button';
    x.setAttribute('aria-label', '关闭');
    x.onclick = () => { ui.banner.hidden = true; };
    ui.banner.appendChild(x);
    ui.banner.hidden = false;
  }

  async function checkSetup() {
    try {
      const r = await gw.request('setup.status', {}, 20000);
      console.log('HERMES_SETUP_STATUS provider_configured=' + (r && r.provider_configured));
      if (r && r.provider_configured === false) {
        showSetupBanner('还没有配置 AI 模型', '在控制台添加服务商和 API Key 后即可对话');
      } else if (!providerAuthRequired) {
        ui.banner.hidden = true;
      }
    } catch (_) { /* older backends: skip the hint */ }
  }

  gw.stateListeners.add(state => {
    updateSubtitle();
    updateSendButton();
    if (state === 'closed' && status.phase === 'running') scheduleReconnect();
  });

  // ───────────────────────────── boot overlay & status page ─────────────────────────────

  function phaseLabel(phase) {
    return ({
      idle: '未启动',
      installing: '正在安装',
      starting: '正在启动',
      running: '运行中',
      stopping: '正在停止',
      stopped: '已停止',
      error: '出错了',
    })[phase] || phase || '—';
  }

  const boot = {
    root: $('#boot'),
    title: $('#boot-title'),
    text: $('#boot-text'),
    progress: $('#boot-progress'),
    action: $('#boot-action'),
  };

  function setProgress(node, value) {
    if (value >= 0) {
      node.classList.remove('indeterminate');
      node.firstElementChild.style.width = Math.round(value * 100) + '%';
    } else {
      node.classList.add('indeterminate');
      node.firstElementChild.style.width = '';
    }
  }

  function renderBoot() {
    const phase = status.phase;
    if (phase === 'running') {
      boot.root.hidden = true;
      return;
    }
    boot.root.hidden = false;
    boot.action.hidden = true;
    $('#boot-logs').hidden = phase !== 'error';
    boot.progress.hidden = false;
    if (phase === 'installing') {
      boot.title.textContent = '首次运行：正在安装运行环境';
      boot.text.textContent = (status.message || '') + '（约需 1–3 分钟，只需一次）';
      setProgress(boot.progress, status.progress);
    } else if (phase === 'starting') {
      boot.title.textContent = '正在启动 Hermes';
      boot.text.textContent = '首次启动需要预热 Python 环境，可能要一两分钟';
      setProgress(boot.progress, -1);
    } else if (phase === 'error') {
      boot.title.textContent = 'Hermes 没有正常运行';
      boot.text.textContent = status.message || '';
      boot.progress.hidden = true;
      boot.action.hidden = false;
      boot.action.textContent = '重新启动';
      boot.action.onclick = () => native('restart');
    } else {
      boot.title.textContent = phase === 'stopping' ? '正在停止…' : 'Hermes 未运行';
      boot.text.textContent = '智能体服务在这台手机上本地运行';
      boot.progress.hidden = phase !== 'stopping';
      setProgress(boot.progress, -1);
      if (phase !== 'stopping') {
        boot.action.hidden = false;
        boot.action.textContent = '启动 Hermes';
        boot.action.onclick = () => native('start');
      }
    }
  }

  const capabilityStates = {
    supported: '支持', partial: '部分支持', experimental: '实验性', unavailable: '不可用',
  };
  const capabilityLabels = {
    webui: 'WebUI', runtime: 'Android runtime', cli_tui: 'CLI / TUI', terminal: '终端',
    skills: 'Skills', plugins: 'Plugins', mcp: 'MCP', browser: '浏览器后端',
    computer_use: 'Computer use', background_service: '后台服务', job_queue: '持久任务队列',
    backup_restore: '备份与恢复', real_device_validation: '真机验收',
  };

  function renderCapabilities() {
    const list = $('#capabilities');
    if (!list) return;
    const declared = status.capabilities || [];
    const capabilities = Array.isArray(declared) ? declared : [];
    const available = capabilities.filter(row => row.state === 'supported' || row.state === 'partial').length;
    $('#capability-summary').textContent = capabilities.length
      ? `${available}/${capabilities.length} 项可用或部分可用`
      : '能力声明暂不可用';
    $('#capability-hint').textContent = [
      status.androidApi ? 'API ' + status.androidApi : '',
      status.abi || '',
    ].filter(Boolean).join(' · ') || '等待 runtime';
    list.innerHTML = '';
    if (!capabilities.length) {
      list.appendChild(el('div', 'muted', 'runtime 尚未返回能力声明'));
      return;
    }
    capabilities.forEach(row => {
      const state = capabilityStates[row.state] || row.state || '未知';
      const item = el('div', 'cap-row ' + (row.state || 'unavailable'));
      item.appendChild(el('span', 'cap-dot'));
      const body = el('div');
      const name = el('div', 'cap-name', capabilityLabels[row.id] || row.id || '未命名能力');
      const badge = el('span', 'cap-state', state);
      name.appendChild(badge);
      body.appendChild(name);
      body.appendChild(el('div', 'cap-reason', row.reason || '未提供说明'));
      item.appendChild(body);
      list.appendChild(item);
    });
  }

  let nativeSettingsGeneration = 0;

  function renderStatusPage() {
    const settingsGeneration = ++nativeSettingsGeneration;
    $('#st-phase').textContent = phaseLabel(status.phase);
    const dot = $('#st-dot');
    dot.className = 'dot big-dot ' + (status.phase === 'running' ? 'ok' : status.phase === 'error' ? 'err' : 'busy');
    $('#st-message').textContent = status.message && status.message !== phaseLabel(status.phase) ? status.message : '';
    const prog = $('#st-progress');
    prog.hidden = status.phase !== 'installing';
    if (!prog.hidden) setProgress(prog, status.progress);
    $('#st-addr').textContent = status.port ? '127.0.0.1:' + status.port : '—';
    $('#st-pid').textContent = status.pid ? String(status.pid) : '—';
    $('#st-payload').textContent = status.payloadId || '—';
    $('#st-runtime-job').textContent = status.runtimeJobId || '—';
    $('#st-runtime-state').textContent = status.runtimeJobState || '—';
    $('#st-app').textContent = status.appVersion || '—';
    $('#st-device').textContent = navigator.userAgent;
    renderCapabilities();
    const running = status.phase === 'running' || status.phase === 'starting' || status.phase === 'installing';
    const busy = running || status.phase === 'stopping';
    $('#btn-start').disabled = busy;
    $('#btn-stop').disabled = !running;
    if (bridge) {
      Promise.all([native('deviceInfo'), native('keepAwake'), native('autoStart'), native('batteryOptimized')])
        .then(([device, awake, autoStart, optimized]) => {
          if (settingsGeneration !== nativeSettingsGeneration) return;
          if (device) $('#st-device').textContent = device;
          $('#opt-awake').checked = awake === true;
          $('#opt-autostart').checked = autoStart === true;
          $('#battery-text').textContent = optimized ? '受系统限制，后台可能被暂停' : '已关闭，后台运行更稳定';
          $('#btn-battery').hidden = optimized !== true;
        });
    }
  }

  const JOB_LABELS = {
    queued: '排队中', running: '运行中', paused: '已暂停', succeeded: '已完成',
    failed: '失败', cancelled: '已取消',
  };

  async function refreshAgentJobs() {
    const list = $('#agent-job-list');
    const diagnostics = $('#agent-diagnostics');
    if (!list || !diagnostics) return;
    try {
      const [jobsResponse, diagnosticsResponse] = await Promise.all([
        fetch('/__android/jobs.json?profile=default', { cache: 'no-store' }),
        fetch('/__android/job-diagnostics.json', { cache: 'no-store' }),
      ]);
      const data = await jobsResponse.json();
      const diag = await diagnosticsResponse.json();
      const notice = diag.notification || {};
      const worker = diag.workerAlive ? 'worker 在线' : 'worker 未启动';
      const visibility = diag.appVisible ? 'app 前台' : 'app 后台';
      const heartbeat = diag.heartbeatAt ? '，heartbeat ' + new Date(diag.heartbeatAt).toLocaleTimeString() : '';
      diagnostics.textContent = worker + '；' + visibility + heartbeat +
        '；' + (notice.batteryOptimized ? '电池优化限制中' : '电池优化已关闭') +
        '；' + (notice.jobChannelEnabled ? '任务通知频道可用' : '任务通知频道已关闭');
      list.innerHTML = '';
      const jobs = data.jobs || [];
      if (!jobs.length) {
        list.appendChild(el('div', 'muted', '暂无后台任务'));
        return;
      }
      jobs.forEach(job => {
        const row = el('div', 'job-row');
        row.dataset.jobId = job.jobId || '';
        row.appendChild(el('div', 'job-title', (JOB_LABELS[job.state] || job.state) + ' · ' + String(job.jobId || '').slice(0, 8)));
        row.appendChild(el('div', 'muted', job.lastError || (job.heartbeatAt ? '最近 heartbeat：' + new Date(job.heartbeatAt).toLocaleTimeString() : '')));
        const actions = el('div', 'buttons small');
        if (job.state === 'paused' || job.state === 'failed') {
          const resume = el('button', 'primary', '恢复');
          resume.type = 'button';
          resume.onclick = () => native('resumeAgentJob', job.jobId).then(ok => { if (ok === true) refreshAgentJobs(); });
          actions.appendChild(resume);
        }
        if (job.state === 'running') {
          const pause = el('button', null, '暂停');
          pause.type = 'button';
          pause.onclick = () => native('pauseAgentJob', job.jobId).then(ok => { if (ok === true) refreshAgentJobs(); });
          actions.appendChild(pause);
        }
        if (!['succeeded', 'cancelled'].includes(job.state)) {
          const cancel = el('button', 'danger', '取消');
          cancel.type = 'button';
          cancel.onclick = () => native('cancelAgentJob', job.jobId).then(ok => { if (ok === true) refreshAgentJobs(); });
          actions.appendChild(cancel);
        }
        row.appendChild(actions);
        list.appendChild(row);
      });
    } catch (_) {
      diagnostics.textContent = '任务诊断暂不可用';
      list.innerHTML = '';
      list.appendChild(el('div', 'muted', '无法读取后台任务状态'));
    }
  }

  async function refreshLog() {
    try {
      const r = await (await fetch('/__android/log.json?n=500', { cache: 'no-store' })).json();
      const pre = $('#log');
      const atBottom = pre.scrollHeight - pre.scrollTop - pre.clientHeight < 40;
      pre.textContent = (r.lines || []).join('\n');
      if (atBottom) pre.scrollTop = pre.scrollHeight;
    } catch (_) { /* ignore */ }
  }

  let lastPhase = '';

  async function pollStatus() {
    try {
      status = await fetchStatus();
    } catch (_) {
      status = { phase: 'idle' };
    }
    if (status.phase !== lastPhase) {
      lastPhase = status.phase;
      if (status.phase !== 'running' && gw.open) gw.close();
    }
    renderBoot();
    if (currentView === 'status') renderStatusPage();
    if (currentView === 'console') syncConsole();
    else if (consoleWasOpen && status.phase === 'running') showView('console');
    updateSubtitle();
    if (status.phase === 'running') ensureConnected();
    const delay = status.phase === 'running' ? 3000 : 800;
    clearTimeout(pollStatus.timer);
    pollStatus.timer = setTimeout(pollStatus, delay);
  }

  // ───────────────────────────── views ─────────────────────────────

  let currentView = 'chat';
  let logTimer = null;
  const PENDING_CONSOLE_KEY = 'hermes.android.pendingConsolePath';
  const CONSOLE_OPEN_KEY = 'hermes.android.consoleOpen';
  let consoleWasOpen = (() => {
    try { return localStorage.getItem(CONSOLE_OPEN_KEY) === '1'; } catch (_) { return false; }
  })();
  let pendingConsolePath = (() => {
    try { return localStorage.getItem(PENDING_CONSOLE_KEY) || null; } catch (_) { return null; }
  })();
  let consoleNavigationTarget = null;
  let consoleRouteRequestPending = false;
  let dashboardReportedPath = null;
  let dashboardCanGoBack = false;
  window.addEventListener('message', event => {
    const frame = $('#console-frame');
    if (!frame || event.source !== frame.contentWindow || event.origin !== 'http://hermes.localhost:' + status.port) return;
    if (event.data && event.data.type === 'hermes-dashboard-history') {
      dashboardCanGoBack = event.data.canGoBack === true;
      const path = event.data.path;
      if (typeof path === 'string' && path.startsWith('/') && !path.startsWith('//')) {
        dashboardReportedPath = path;
        pendingConsolePath = path;
        try { localStorage.setItem(PENDING_CONSOLE_KEY, path); } catch (_) { /* ignore */ }
      }
    }
  });

  function sendDashboardLocale() {
    const frame = $('#console-frame');
    if (!frame || !frame.contentWindow || status.phase !== 'running') return;
    frame.contentWindow.postMessage({ type: 'hermes-dashboard-set-locale', locale: 'zh' },
      'http://hermes.localhost:' + status.port);
  }

  const consoleFrame = $('#console-frame');
  if (consoleFrame) consoleFrame.addEventListener('load', () => {
    consoleNavigationTarget = null;
    consoleRouteRequestPending = false;
    sendDashboardLocale();
  });

  function syncConsole(path) {
    const frame = $('#console-frame');
    const offline = $('#console-offline');
    if (path && path.startsWith('/') && !path.startsWith('//')) {
      dashboardReportedPath = null;
      consoleNavigationTarget = path;
      consoleRouteRequestPending = true;
      pendingConsolePath = path;
      try { localStorage.setItem(PENDING_CONSOLE_KEY, path); } catch (_) { /* ignore */ }
    }
    const running = status.phase === 'running';
    offline.classList.toggle('show', !running);
    const target = pendingConsolePath;
    if (running) {
      const consolePath = target || '/';
      const origin = 'http://hermes.localhost:' + status.port;
      const desired = origin + consolePath;
      const currentSrc = frame.getAttribute('src') || '';
      const sameDocumentPath = dashboardReportedPath === consolePath;
      let needsRuntimeLoad = !currentSrc || currentSrc === 'about:blank';
      if (!needsRuntimeLoad) {
        try { needsRuntimeLoad = new URL(currentSrc).origin !== origin; }
        catch (_) { needsRuntimeLoad = true; }
      }
      if (needsRuntimeLoad || (!sameDocumentPath && consoleNavigationTarget === consolePath && consoleRouteRequestPending)) {
        dashboardCanGoBack = false;
        dashboardReportedPath = null;
        frame.setAttribute('src', desired);
        consoleRouteRequestPending = false;
      }
    }
  }

  function showView(name, consolePath) {
    currentView = name;
    if (name === 'console') {
      consoleWasOpen = true;
      try { localStorage.setItem(CONSOLE_OPEN_KEY, '1'); } catch (_) { /* ignore */ }
    } else if (name === 'chat' || name === 'status') {
      consoleWasOpen = false;
      try { localStorage.setItem(CONSOLE_OPEN_KEY, '0'); } catch (_) { /* ignore */ }
    }
    document.querySelectorAll('.view').forEach(v => v.classList.toggle('active', v.id === 'view-' + name));
    document.querySelectorAll('#tabs button').forEach(b => b.classList.toggle('active', b.dataset.view === name));
    clearInterval(logTimer);
    if (name === 'console') syncConsole(consolePath);
    if (name === 'status') {
      renderStatusPage();
      refreshLog();
      refreshAgentJobs();
      logTimer = setInterval(refreshLog, 2000);
    }
  }

  window.hermesOpenConsole = function (path) { showView('console', path); };

  document.querySelectorAll('#tabs button').forEach(b => {
    b.addEventListener('click', () => showView(b.dataset.view));
  });
  $('#btn-sessions').onclick = openDrawer;
  $('#btn-new').onclick = () => newChat(true);
  $('#btn-drawer-new').onclick = () => newChat(true);
  $('#drawer [data-close]').onclick = closeDrawer;

  $('#btn-start').onclick = () => native('start');
  $('#btn-stop').onclick = () => native('stop');
  $('#btn-restart').onclick = () => native('restart');
  $('#btn-battery').onclick = () => native('requestBatteryExemption');
  $('#opt-awake').onchange = ev => {
    nativeSettingsGeneration++;
    native('setKeepAwake', ev.target.checked);
  };
  $('#opt-autostart').onchange = ev => {
    nativeSettingsGeneration++;
    native('setAutoStart', ev.target.checked);
  };
  $('#btn-log-refresh').onclick = refreshLog;
  $('#agent-jobs-refresh').onclick = refreshAgentJobs;
  $('#boot-logs').onclick = () => showView('status');
  $('#btn-log-copy').onclick = () => copy($('#log').textContent);

  // Hooks called by MainActivity.
  window.hermesBack = function () {
    if (!$('#drawer').hidden) { closeDrawer(); return true; }
    if (currentView === 'console') {
      if (window.hermesHistoryBridgeAvailable === false) {
        toast('当前系统 WebView 不支持控制台历史返回');
        showView('chat');
        return true;
      }
      if (dashboardCanGoBack) {
        const frame = $('#console-frame');
        frame.contentWindow.postMessage({ type: 'hermes-dashboard-back' }, 'http://hermes.localhost:' + status.port);
        return true;
      }
      showView('chat');
      return true;
    }
    if (currentView !== 'chat') { showView('chat'); return true; }
    return false;
  };

  window.hermesAgentJob = function (jobId) {
    showView('status');
    refreshAgentJobs().then(() => {
      const row = Array.from(document.querySelectorAll('.job-row'))
        .find(item => item.dataset.jobId === String(jobId || ''));
      if (row) row.scrollIntoView({ block: 'center', behavior: 'smooth' });
    });
  };

  let sharedDeliveryInFlight = false;
  let sharedDeliveryQueued = false;
  let deliveredSharedGeneration = null;
  window.hermesShared = function () {
    if (!bridge) return;
    if (sharedDeliveryInFlight) {
      sharedDeliveryQueued = true;
      return;
    }
    sharedDeliveryInFlight = true;
    const retry = attempt => new Promise(resolve => {
      setTimeout(() => resolve(deliver(attempt)), 500);
    });
    const deliver = attempt => native('takeSharedText').then(payload => {
      if (payload === null) return attempt < 6 ? retry(attempt + 1) : null;
      const text = payload && payload.text;
      if (!text) {
        deliveredSharedGeneration = null;
        return null;
      }
      if (payload.generation !== deliveredSharedGeneration) {
        deliveredSharedGeneration = payload.generation;
        showView('chat');
        ui.input.value = ui.input.value ? ui.input.value + '\n' + text : text;
        autosize();
        ui.input.focus();
      }
      return native('clearSharedText', payload.generation).then(cleared => {
        if (cleared === true || cleared === false) return deliver(0);
        return attempt < 6 ? retry(attempt + 1) : null;
      });
    });
    deliver(0).finally(() => {
      sharedDeliveryInFlight = false;
      if (sharedDeliveryQueued) {
        sharedDeliveryQueued = false;
        window.hermesShared();
      }
    });
  };

  window.hermesResume = function () {
    pollStatus();
  };

  // ───────────────────────────── start ─────────────────────────────

  // The dashboard is isolated on a different loopback port; its own locale controls its labels.
  $('#console-frame').addEventListener('load', () => {
    // Do not inspect contentDocument across the dashboard origin boundary.
  });

  updateSendButton();
  pollStatus();
  window.hermesShared();
})();
