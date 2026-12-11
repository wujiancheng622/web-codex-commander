import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {readFile} from 'node:fs/promises';
import {join} from 'node:path';
import {setTimeout as delay} from 'node:timers/promises';

const [edge, profile, url, slug] = process.argv.slice(2);
assert.equal(new URL(url).hostname, '127.0.0.1');
assert.notEqual(new URL(url).port, '18765');
const browser = spawn(edge, [
  '--headless=new', '--disable-gpu', '--no-first-run', '--disable-background-networking',
  '--disable-extensions', '--remote-debugging-port=0', '--user-data-dir=' + profile, 'about:blank',
], {windowsHide: true, stdio: 'ignore'});
const messages = [];
let socket;

async function until(check, limit = 15000) {
  const deadline = Date.now() + limit;
  while (Date.now() < deadline) {
    const result = await check();
    if (result) return result;
    if (browser.exitCode !== null) throw new Error('Edge exited ' + browser.exitCode);
    await delay(50);
  }
  throw new Error('Headless Edge verification timed out');
}

try {
  const port = await until(async () => {
    try {
      return (await readFile(join(profile, 'DevToolsActivePort'), 'utf8')).split(/\r?\n/)[0];
    } catch {
      return null;
    }
  });
  assert.match(port, /^\d+$/);
  assert.notEqual(port, '18765');
  const targets = await (await fetch('http://127.0.0.1:' + port + '/json/list')).json();
  socket = new WebSocket(targets.find(target => target.type === 'page').webSocketDebuggerUrl);
  await new Promise((resolve, reject) => {
    socket.addEventListener('open', resolve, {once: true});
    socket.addEventListener('error', reject, {once: true});
  });
  let next = 0;
  const pending = new Map();
  socket.addEventListener('message', event => {
    const message = JSON.parse(event.data);
    if (message.id) {
      pending.get(message.id)?.(message);
      pending.delete(message.id);
    } else {
      messages.push(message);
    }
  });
  const send = (method, params = {}) => new Promise((resolve, reject) => {
    const id = ++next;
    pending.set(id, outcome => outcome.error ? reject(new Error(outcome.error.message)) : resolve(outcome.result));
    socket.send(JSON.stringify({id, method, params}));
  });
  for (const domain of ['Runtime', 'Log', 'Page']) await send(domain + '.enable');
  await send('Page.navigate', {url});
  const evaluate = async expression => (await send('Runtime.evaluate', {expression, returnByValue: true})).result.value;
  await until(() => evaluate("document.readyState === 'complete' && !!document.getElementById('btn-worktrees')"));
  await evaluate("document.getElementById('btn-worktrees').click()");
  const card = await until(() => evaluate([
    '(() => {',
    "const row = document.querySelector('#worktree-items article');",
    "return row && document.querySelector('#worktree-drawer').open && {",
    "name: row.querySelector('a')?.textContent, injected: !!row.querySelector('img'),",
    "hasSnapshot: [...row.querySelectorAll('button')].some(button => button.textContent === '快进合并'),",
    "ran: !!globalThis.wccXss, inline: document.querySelectorAll('script:not([src]), style, [style]').length};",
    '})()',
  ].join('\n')));
  assert.deepEqual(card, {name: slug, injected: false, hasSnapshot: true, ran: false, inline: 0});
  await evaluate("Array.from(document.querySelectorAll('#worktree-items button')).find(b => b.textContent === '快进合并').click()");
  assert.equal(await evaluate("document.getElementById('worktree-confirm').open && document.getElementById('worktree-confirm-snapshot').textContent.split('\\n').length"), 8);
  const failures = messages.filter(msg => msg.method === 'Runtime.exceptionThrown'
    || (msg.method === 'Runtime.consoleAPICalled' && msg.params.type === 'error')
    || (msg.method === 'Log.entryAdded' && /content security policy|violat.*directive|refused to/i.test(msg.params.entry.text)));
  assert.deepEqual(failures, []);
  console.log('Edge drawer, frozen snapshot, escaped text and CSP: PASS (0 errors)');
  await Promise.race([send('Browser.close'), delay(500)]);
} finally {
  socket?.close();
  if (browser.exitCode === null) browser.kill();
}
