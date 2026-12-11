import assert from 'node:assert/strict';
import {webcrypto as crypto} from 'node:crypto';
import {readFile} from 'node:fs/promises';
import {test} from 'node:test';
import vm from 'node:vm';

const read = name => readFile(new URL('../chrome-extension/' + name, import.meta.url), 'utf8');
const background = await read('background.js');
const content = await read('content.js');
const worktree = 'wt_' + 'd'.repeat(32);
const sender = {id: 'fixture', frameId: 0, url: 'https://gemini.google.com/app/a'};

function backend(storage = {}) {
  const events = {};
  const notices = [];
  const listen = name => ({addListener(handler) { events[name] = handler; }});
  const chrome = {
    runtime: {id: 'fixture', onMessage: listen('message'), onInstalled: listen('installed'), onStartup: listen('startup')},
    alarms: {onAlarm: listen('alarm'), get: async () => true},
    notifications: {onClicked: listen('click')},
    webNavigation: {onHistoryStateUpdated: listen('navigate')},
    tabs: {async sendMessage(id, message, options) { notices.push([id, message.type, options.frameId]); }},
    storage: {local: {
      async get(key) { return {[key]: structuredClone(storage[key])}; },
      async set(values) { Object.assign(storage, structuredClone(values)); },
    }},
  };
  let picker = async () => ({ok: true, json: async () => ({items: []})});
  const ctx = vm.createContext({
    chrome, crypto, URL, URLSearchParams, AbortSignal, fetch: (...args) => picker(...args),
  });
  vm.runInContext(background, ctx);
  const send = (type, payload = {}, from = sender) => new Promise(resolve => events.message({type, ...payload}, from, resolve));
  return {
    storage, notices, events, send, setPicker: fn => { picker = fn; },
    get: key => send('WCC_WORKTREE_GET', {key}),
    set: (key, value, version) => send('WCC_WORKTREE_SET', {key, value, version}),
  };
}

test('conversation bindings are independent and CAS survives competing tabs', async () => {
  const worker = backend();
  const a = 'conv:app:a';
  const b = 'conv:gem:g:a';
  const first = await worker.get(a);
  assert.equal(first.value, null);
  const outcomes = await Promise.all([worker.set(a, worktree, first.version),
    worker.set(a, 'original', first.version)]);
  assert.equal(outcomes[0].ok, true);
  assert.equal(outcomes[1].conflict, true);
  const other = await worker.get(b);
  assert.equal(other.value, null);
  assert.equal((await worker.set(b, 'original', other.version)).ok, true);
  assert.equal((await worker.get(a)).value, worktree);
  assert.equal((await worker.get(b)).value, 'original');
  const restarted = backend(worker.storage);
  assert.equal((await restarted.set(a, 'original', outcomes[0].version)).conflict, true);
  assert.equal((await restarted.get(a)).value, worktree);
});

test('200-entry LRU touches on read, evicts and invalidates stale CAS tokens', async () => {
  const worker = backend();
  async function insert(index) {
    const key = 'conv:app:' + index;
    return worker.set(key, 'original', (await worker.get(key)).version);
  }
  for (let i = 0; i < 200; i++) assert.equal((await insert(i)).ok, true);
  const doomed = await worker.get('conv:app:1');
  await worker.get('conv:app:0');
  await worker.get('conv:app:2');
  for (let i = 3; i < 200; i++) await worker.get('conv:app:' + i);
  await insert(200);
  assert.equal(Object.keys(worker.storage.wccConvWorktrees.entries).length, 200);
  assert.equal((await worker.get('conv:app:1')).value, null);
  assert.equal((await worker.get('conv:app:0')).value, 'original');
  assert.equal((await worker.set('conv:app:1', worktree, doomed.version)).conflict, true);
});

test('storage, picker and SPA navigation require the top Gemini frame', async () => {
  const worker = backend();
  for (const change of [{id: 'other'}, {frameId: 1}, {url: 'https://gemini.google.com.bad.invalid/app/x'},
    {tab: {url: 'https://other.invalid'}}]) {
    const rejected = await worker.send('WCC_WORKTREE_GET', {key: 'conv:app:a'}, {...sender, ...change});
    assert.equal(rejected.reason, 'forbidden');
  }
  worker.events.navigate({frameId: 1, tabId: 1, url: sender.url});
  worker.events.navigate({frameId: 0, tabId: 2, url: sender.url});
  assert.deepEqual(worker.notices, [[2, 'WCC_WORKTREE_NAV', 0]]);
  worker.setPicker(async address => {
    const url = new URL(address);
    assert.equal(url.searchParams.get('id'), worktree);
    assert.equal(url.searchParams.get('view'), 'picker');
    return {ok: false, status: 404};
  });
  assert.equal((await worker.send('WCC_WORKTREE_PICKER', {id: worktree})).reason, 'unsupported');
  worker.setPicker(async () => { throw new Error('offline'); });
  assert.equal((await worker.send('WCC_WORKTREE_PICKER')).reason, 'offline');
});

function frontend() {
  const location = {pathname: '/app/a'};
  const core = content.replace('  loadPrefs(() => {', [
    '  globalThis.fixture = {conversationKey, buildDirective, generateRequestId, canRollback, selection, chooseWorktree,',
    '    syncNavigation, interceptMainSubmit, state, currentOrigin: () => ({key: currentKey(), seq: navSeq, draftNonce}),',
    '    setBound: value => {activeKey = currentKey(); binding = {value};}};',
    '  return;',
    '  loadPrefs(() => {',
  ].join('\n'));
  const editor = {
    tagName: 'TEXTAREA', value: 'draft', closest: () => null,
    getBoundingClientRect: () => ({width: 500, height: 50, bottom: 50}),
  };
  const vmScope = vm.createContext({
    chrome: {
      runtime: {onMessage: {addListener() {}}},
      storage: {onChanged: {addListener() {}}},
    },
    crypto, location,
    document: {addEventListener() {}, getElementById: () => null, querySelectorAll: () => [editor]},
    window: {addEventListener() {}},
  });
  vm.runInContext(core, vmScope);
  return {...vmScope.fixture, location, editor};
}

test('route capsule generates reserved request and worktree selector as a pair', () => {
  const ui = frontend();
  assert.equal(ui.conversationKey('/app/a'), 'conv:app:a');
  assert.equal(ui.conversationKey('/gem/g/a'), 'conv:gem:g:a');
  assert.match(ui.conversationKey('/app'), /^draft:/);
  assert.match(ui.buildDirective(undefined, 'new:fixture'), / req=wcc_wt_[a-z0-9]+_[a-z0-9]+ wt=new:fixture\]$/);
  assert.match(ui.buildDirective(undefined, worktree), new RegExp(' wt=' + worktree + '\\]$'));
  assert.match(ui.buildDirective(), / req=wcc_[a-z0-9]+_[a-z0-9]+\]$/);
  assert.throws(() => ui.buildDirective('wcc_wt_a_b'), /Unpaired/);
});

test('restore gate uses the live pathname, navigation sequence and exact editor content', () => {
  const ui = frontend();
  const origin = ui.currentOrigin();
  ui.editor.value = 'injected';
  assert.equal(ui.canRollback(origin, ui.editor, 'injected'), true);
  ui.editor.value = 'edited';
  assert.equal(ui.canRollback(origin, ui.editor, 'injected'), false);
  ui.editor.value = 'injected';
  ui.location.pathname = '/app/b';
  assert.equal(ui.canRollback(origin, ui.editor, 'injected'), false);
  ui.syncNavigation();
  ui.location.pathname = '/app/a';
  assert.equal(ui.canRollback(origin, ui.editor, 'injected'), false);
});

test('unrestored history binding blocks armed submission before generating a capsule', () => {
  const ui = frontend();
  ui.state.armed = true;
  ui.state.armedHref = '/app/a';
  ui.setBound(null);
  let prevented = 0;
  ui.interceptMainSubmit({preventDefault() { prevented++; }, stopPropagation() {}, stopImmediatePropagation() {}});
  assert.equal(prevented, 1);
  assert.equal(ui.editor.value, 'draft');
  assert.equal(ui.state.injecting, false);
});

test('existing conversation supports transient one-shot new worktree selection without persisting new', async () => {
  const ui = frontend();
  ui.setBound('original');
  assert.equal(ui.selection(), 'original');
  await ui.chooseWorktree('new');
  assert.equal(ui.selection(), 'new');
  ui.location.pathname = '/app/b';
  ui.syncNavigation();
  assert.equal(ui.selection(), null);
});
