const VIEWER = 'http://127.0.0.1:18765';
const STATUS_ALARM = 'wcc-web-status';
const STATUS_KEY = 'wccWebStatus';
const NOTIFICATION_PREFIX = 'wcc-done-';
const MAX_NOTIFIED_IDS = 128;
let polling = false;

async function ensureStatusAlarm() {
  if (!(await chrome.alarms.get(STATUS_ALARM))) {
    await chrome.alarms.create(STATUS_ALARM, { periodInMinutes: 1 });
  }
}

async function pollStatus() {
  if (polling) return;
  polling = true;
  try {
    const previous = (await chrome.storage.local.get(STATUS_KEY))[STATUS_KEY];
    const query = new URLSearchParams({
      since_ts: String(previous?.lastCursorTs ?? 0),
      since_id: previous?.lastCursorId ?? '',
      origin: 'all',
    });
    const response = await fetch(`${VIEWER}/api/web-status?${query}`, {
      cache: 'no-store',
      signal: AbortSignal.timeout(10000),
    });
    if (!response.ok) return;
    const {active, completed} = await response.json();
    const latest = completed.at(-1);
    const latestDirect = completed.filter(run => run.source === 'b').at(-1);
    const notifiedIds = new Set(previous?.notifiedIds || []);
    const lastState = latestDirect?.state ?? previous?.lastState ?? null;
    const persist = cursor => chrome.storage.local.set({
      [STATUS_KEY]: {
        lastCursorTs: cursor?.finished_ts ?? previous?.lastCursorTs ?? 0,
        lastCursorId: cursor?.id ?? previous?.lastCursorId ?? '',
        notifiedIds: Array.from(notifiedIds).slice(-MAX_NOTIFIED_IDS),
        active,
        lastState,
      },
    });
    if (!previous) {
      await persist(latest);
      return;
    }
    for (const run of completed) {
      if (run.source !== 'b' || notifiedIds.has(run.id)) continue;
      notifiedIds.add(run.id);
      if (notifiedIds.size > MAX_NOTIFIED_IDS) notifiedIds.delete(notifiedIds.values().next().value);
      await persist(run);
      const model = [run.model, run.effort].filter(Boolean).join('/');
      const duration = run.duration_sec == null ? '耗时未知' : `${run.duration_sec}s`;
      try {
        await chrome.notifications.create(NOTIFICATION_PREFIX + run.id, {
          type: 'basic',
          iconUrl: 'icon.png',
          title: `Codex ${run.state}`,
          message: [run.channel, model, duration].filter(Boolean).join(' · '),
          contextMessage: run.id,
        });
      } catch (error) {
        console.warn('WCC notification unavailable', error);
      }
    }
    await persist(latest);
  } catch (error) {
    console.debug('WCC status polling unavailable', error);
  } finally {
    polling = false;
  }
}

chrome.alarms.onAlarm.addListener(alarm => {
  if (alarm.name === STATUS_ALARM) void pollStatus();
});
chrome.runtime.onInstalled.addListener(() => {
  void ensureStatusAlarm();
  void pollStatus();
});
chrome.runtime.onStartup.addListener(() => {
  void ensureStatusAlarm();
  void pollStatus();
});
chrome.notifications.onClicked.addListener(id => {
  if (!id.startsWith(NOTIFICATION_PREFIX)) return;
  const runId = id.slice(NOTIFICATION_PREFIX.length);
  void chrome.tabs.create({url: `${VIEWER}/web?source=b&run=${encodeURIComponent(runId)}`});
});
void ensureStatusAlarm();

const CONVERSATIONS = 'wccConvWorktrees';
const epoch = crypto.randomUUID();
const conversationKey = /^conv:(?:app:[\w-]+|gem:[\w-]+:[\w-]+)$/;
const worktreeId = /^wt_[a-f0-9]{32}$/;
let bindings = Promise.resolve();

function geminiUrl(url) {
  try {
    return new URL(url).origin === 'https://gemini.google.com';
  } catch {
    return false;
  }
}

function validSender(sender) {
  return sender.id === chrome.runtime.id && sender.frameId === 0 && geminiUrl(sender.url)
    && (!sender.tab?.url || geminiUrl(sender.tab.url));
}

function bindingRequest(message) {
  const task = bindings.then(async () => {
    const {key, value, version} = message;
    if (typeof key !== 'string' || key.length > 256 || !conversationKey.test(key)) return {ok: false};
    const state = (await chrome.storage.local.get(CONVERSATIONS))[CONVERSATIONS]
      || {clock: 0, access: 0, entries: {}};
    let entry = state.entries[key];
    const token = () => epoch + ':' + (entry ? entry.version : 'missing:' + state.clock);
    if (message.type === 'WCC_WORKTREE_SET') {
      if (value !== 'original' && !worktreeId.test(value)) return {ok: false};
      if (version !== token()) return {ok: false, conflict: true};
      entry = {value, version: ++state.clock, access: ++state.access};
      state.entries[key] = entry;
      const keys = Object.keys(state.entries);
      if (keys.length > 200) {
        keys.sort((a, b) => state.entries[a].access - state.entries[b].access);
        for (const evicted of keys.slice(0, keys.length - 200)) delete state.entries[evicted];
      }
    } else if (entry) {
      entry.access = ++state.access;
    }
    await chrome.storage.local.set({[CONVERSATIONS]: state});
    return {ok: true, value: entry?.value ?? null, version: token()};
  });
  bindings = task.catch(() => {});
  return task;
}

async function pickerRequest({id, offset = 0}) {
  if ((id !== undefined && !worktreeId.test(id)) || !Number.isInteger(offset) || offset < 0 || offset > 1000000) {
    return {ok: false, reason: 'invalid'};
  }
  const query = new URLSearchParams({view: 'picker', status: 'active', limit: '50', offset: String(offset)});
  if (id) query.set('id', id);
  try {
    const response = await fetch(VIEWER + '/api/worktrees?' + query, {cache: 'no-store', signal: AbortSignal.timeout(5000)});
    if (!response.ok) return {ok: false, reason: response.status === 404 ? 'unsupported' : 'unavailable'};
    const data = await response.json();
    return {ok: true, items: data.items, next_offset: data.next_offset};
  } catch {
    return {ok: false, reason: 'offline'};
  }
}

chrome.webNavigation.onHistoryStateUpdated.addListener(({frameId, tabId, url}) => {
  if (frameId === 0 && geminiUrl(url)) {
    chrome.tabs.sendMessage(tabId, {type: 'WCC_WORKTREE_NAV'}, {frameId: 0}).catch(() => {});
  }
}, {url: [{schemes: ['https'], hostEquals: 'gemini.google.com'}]});

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (['WCC_WORKTREE_GET', 'WCC_WORKTREE_SET', 'WCC_WORKTREE_PICKER'].includes(msg?.type)) {
    if (!validSender(sender)) {
      sendResponse({ok: false, reason: 'forbidden'});
      return false;
    }
    const result = msg.type === 'WCC_WORKTREE_PICKER' ? pickerRequest(msg) : bindingRequest(msg);
    result.then(sendResponse, () => sendResponse({ok: false, reason: 'storage_unavailable'}));
    return true;
  }
  if (!msg || msg.type !== 'WCC_CAPTURE_PROMPT' || !msg.payload) {
    return false;
  }
  if (!validSender(sender)) {
    sendResponse({ok: false, reason: 'forbidden'});
    return false;
  }
  fetch(`${VIEWER}/api/capture`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(msg.payload),
  })
    .then((res) => sendResponse({ ok: res.ok, status: res.status }))
    .catch(() => sendResponse({ ok: false }));
  return true;
});
