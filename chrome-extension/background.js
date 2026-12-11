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

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (!msg || msg.type !== 'WCC_CAPTURE_PROMPT' || !msg.payload) {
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
