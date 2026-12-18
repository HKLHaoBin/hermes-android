'use strict';
// Execute source-extracted shell/history/i18n functions in minimal DOM VMs.
// This is not a browser, WebView, Android or device acceptance test.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const root = path.resolve(__dirname, '..');
const app = fs.readFileSync(path.join(root, 'android/app/src/main/assets/ui/app.js'), 'utf8').replace(/\r\n/g, '\n');
const modelSetup = fs.readFileSync(path.join(root, 'android/app/src/main/assets/ui/model_setup.js'), 'utf8').replace(/\r\n/g, '\n');
const activity = fs.readFileSync(path.join(root, 'android/app/src/main/java/io/github/hermesandroid/MainActivity.kt'), 'utf8').replace(/\r\n/g, '\n');
const i18n = fs.readFileSync(path.join(root, 'android/app/src/main/assets/ui/console-i18n.js'), 'utf8');
function between(text, start, end) {
  const first = text.indexOf(start);
  const last = text.indexOf(end, first + start.length);
  assert.ok(first >= 0 && last > first, 'production extraction boundaries must exist');
  return text.slice(first, last);
}
function storage() {
  const values = new Map();
  return { values, getItem: key => values.get(key) ?? null, setItem: (key, value) => values.set(key, String(value)) };
}
function shell() {
  const callbacks = {};
  const writes = [];
  const sent = [];
  const frame = {
    src: '', contentWindow: { postMessage: (...args) => sent.push(args) },
    getAttribute() { return this.src; },
    setAttribute(name, value) { assert.equal(name, 'src'); this.src = value; writes.push(value); },
    addEventListener(name, fn) { callbacks['frame:' + name] = fn; },
  };
  const localStorage = storage();
  const context = {
    URL, status: { phase: 'running', port: 9123 }, localStorage,
    window: { addEventListener: (name, fn) => { callbacks[name] = fn; } },
    $: name => name === '#console-frame' ? frame : { classList: { toggle() {} } },
  };
  vm.createContext(context);
  vm.runInContext(between(app, '  const PENDING_CONSOLE_KEY =', '\n  function showView(') +
    '\nthis.sync = syncConsole; this.state = () => ({pendingConsolePath, dashboardReportedPath, dashboardCanGoBack});', context);
  return { context, frame, writes, sent, callbacks, localStorage };
}
function dashboard() {
  const callbacks = {};
  const sent = [];
  const localStorage = storage();
  const parent = { postMessage: (...args) => sent.push(args) };
  const location = { href: 'http://hermes.localhost:9123/models', pathname: '/models', search: '?tab=keys', hash: '#entry', reloads: 0,
    reload() { this.reloads += 1; } };
  let backs = 0;
  const context = {
    window: { parent, addEventListener: (name, fn) => { callbacks[name] = fn; } },
    location, localStorage,
    history: { pushState() {}, replaceState() {}, back() { backs += 1; } },
  };
  vm.createContext(context);
  let code = between(activity, '        val script = ("""', '""".trimIndent() + "\\n" + localizationScript');
  code = code.slice(code.indexOf('"""') + 3).replace(/\$parentOrigin/g, 'http://hermes.localhost:19123');
  vm.runInContext(code, context);
  return { context, callbacks, sent, location, localStorage, parent, backs: () => backs };
}

test('iframe polling preserves a reported same-document route instead of resetting src', () => {
  const f = shell();
  f.context.sync('/models');
  assert.deepEqual(f.writes, ['http://hermes.localhost:9123/models']);
  f.callbacks['frame:load']();
  f.callbacks.message({ source: f.frame.contentWindow, origin: 'http://hermes.localhost:9123',
    data: { type: 'hermes-dashboard-history', canGoBack: true, path: '/files?view=all#current' } });
  f.context.sync();
  f.context.sync();
  assert.equal(f.writes.length, 1);
  assert.equal(f.localStorage.getItem('hermes.android.pendingConsolePath'), '/files?view=all#current');
});

test('explicit console navigation wins over a dashboard pushState route with the same iframe src', () => {
  const f = shell();
  f.context.sync('/models');
  f.callbacks['frame:load']();
  f.callbacks.message({ source: f.frame.contentWindow, origin: 'http://hermes.localhost:9123',
    data: { type: 'hermes-dashboard-history', path: '/files', canGoBack: true } });
  f.context.sync('/models');
  assert.equal(f.writes.at(-1), 'http://hermes.localhost:9123/models');
  assert.equal(f.writes.length, 2);
});

test('a new runtime port reloads the retained route even after same-document history', () => {
  const f = shell();
  f.context.sync('/models');
  f.callbacks['frame:load']();
  f.callbacks.message({ source: f.frame.contentWindow, origin: 'http://hermes.localhost:9123',
    data: { type: 'hermes-dashboard-history', path: '/files#current' } });
  f.context.status.port = 9124;
  f.context.sync();
  assert.equal(f.writes.at(-1), 'http://hermes.localhost:9124/files#current');
});

test('offline routing is retained without loading until the runtime is ready', () => {
  const f = shell();
  f.context.status.phase = 'stopped';
  f.context.sync('/models?tab=keys');
  assert.equal(f.writes.length, 0);
  f.context.status.phase = 'running';
  f.context.sync();
  assert.equal(f.writes.at(-1), 'http://hermes.localhost:9123/models?tab=keys');
});

test('root settings query route is passed through to the embedded console', () => {
  const f = shell();
  f.context.sync('/?panel=settings');
  assert.deepEqual(f.writes, ['http://hermes.localhost:9123/?panel=settings']);
});

test('model setup actions use the authenticated console settings view', () => {
  const setup = between(modelSetup, "  document.addEventListener('DOMContentLoaded', function () {", '\n  });\n})();');
  assert.equal((setup.match(/openConsole\('\/\?panel=settings'\);/g) || []).length, 3);
  assert.match(setup, /const oauth = \$\('#ai-oauth'\)/);
  assert.match(setup, /const models = \$\('#ai-models'\)/);
  assert.match(setup, /const apiKey = \$\('#ai-apikey'\)/);
  assert.doesNotMatch(setup, /openConsole\('\/(?:env|models)'\);/);
});

test('setup banner uses the authenticated console settings view', () => {
  const setup = between(app, '  function showSetupBanner(heading, detail) {', '\n  async function checkSetup() {');
  assert.match(setup, /showView\('console', '\/\?panel=settings'\)/);
  assert.doesNotMatch(setup, /showView\('console', '\/(?:env|models)'\)/);
});

test('history messages from another origin or another window cannot retarget the console', () => {
  const f = shell();
  f.context.sync('/models');
  for (const [source, origin] of [[{}, 'http://hermes.localhost:9123'], [f.frame.contentWindow, 'http://other.invalid']]) {
    f.callbacks.message({ source, origin, data: { type: 'hermes-dashboard-history', path: '/unexpected', canGoBack: true } });
  }
  assert.equal(f.context.state().pendingConsolePath, '/models');
  assert.equal(f.context.state().dashboardCanGoBack, false);
  f.context.sync('//other.invalid');
  assert.equal(f.writes.length, 1);
});

test('dashboard reports pathname/query/hash to only the fixed parent origin', () => {
  const f = dashboard();
  assert.equal(f.sent[0][0].path, '/models?tab=keys#entry');
  assert.equal(f.sent[0][1], 'http://hermes.localhost:19123');
  f.context.history.pushState({}, '', '/next');
  assert.equal(f.sent.at(-1)[0].canGoBack, true);
});

test('dashboard back, locale and reload controls reject forged origin and source', () => {
  const f = dashboard();
  for (const type of ['hermes-dashboard-back', 'hermes-dashboard-reload', 'hermes-dashboard-set-locale']) {
    for (const [source, origin] of [[{}, 'http://hermes.localhost:19123'], [f.parent, 'http://other.invalid']]) {
      f.callbacks.message({ source, origin, data: { type, locale: 'zh' } });
    }
  }
  assert.equal(f.backs(), 0);
  assert.equal(f.location.reloads, 0);
  assert.equal(f.localStorage.getItem('hermes-lang'), null);
  f.callbacks.message({ source: f.parent, origin: 'http://hermes.localhost:19123', data: { type: 'hermes-dashboard-back' } });
  assert.equal(f.backs(), 1);
});

test('locale synchronization uses the pinned locale API without reloading a retained route', () => {
  const f = dashboard();
  const locales = [];
  let applications = 0;
  f.context.window.setLocale = locale => locales.push(locale);
  f.context.window.applyLocaleToDOM = () => { applications += 1; };
  const event = { source: f.parent, origin: 'http://hermes.localhost:19123',
    data: { type: 'hermes-dashboard-set-locale', locale: 'zh' } };
  f.callbacks.message(event);
  f.callbacks.message(event);
  assert.equal(f.location.reloads, 0);
  assert.deepEqual(locales, ['zh', 'zh']);
  assert.equal(applications, 2);
  assert.equal(f.localStorage.getItem('hermes-lang'), 'zh');
  f.localStorage.setItem = () => { throw new Error('storage denied'); };
  assert.doesNotThrow(() => f.callbacks.message(event));
  assert.equal(f.location.reloads, 0);
});

function element(name, children = [], attrs = {}) {
  const node = { nodeType: 1, nodeName: name, children: children.filter(child => child.nodeType === 1),
    classList: { add() {} }, getAttribute: key => attrs[key] || null, setAttribute: (key, value) => { attrs[key] = value; },
    querySelectorAll: () => [], appendChild() {}, attrs };
  node.firstChild = children[0] || null;
  children.forEach((child, i) => { child.nextSibling = children[i + 1] || null; child.parentElement = node; });
  return node;
}
function text(value) { return { nodeType: 3, nodeValue: value }; }

test('Chinese fallback translates exact labels but leaves code, input values and unknown text intact', () => {
  const label = text('  Chat  ');
  const unknown = text('not a UI label');
  const code = text('Chat');
  const inputText = text('Chat');
  const input = element('INPUT', [inputText], { placeholder: 'Search', value: 'Chat' });
  const body = element('BODY', [element('DIV', [label]), element('PRE', [code]), input, element('SPAN', [unknown])]);
  const doc = { body, head: { appendChild() {} }, createElement: () => ({}), defaultView: {} };
  const context = { window: {} };
  vm.createContext(context);
  vm.runInContext(i18n, context);
  context.window.installConsoleI18n(doc);
  assert.equal(label.nodeValue, '  对话  ');
  assert.equal(code.nodeValue, 'Chat');
  assert.equal(inputText.nodeValue, 'Chat');
  assert.equal(input.attrs.value, 'Chat');
  assert.equal(unknown.nodeValue, 'not a UI label');
  assert.doesNotThrow(() => context.window.installConsoleI18n(doc));
});
