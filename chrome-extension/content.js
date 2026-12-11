(() => {
  'use strict';

  const ROOT_ID = 'web-codex-commander-root';
  const TOGGLE_ID = 'web-codex-commander-toggle';
  const STORAGE_KEY = 'wcc_prefs_v1';
  const MCP_PLUGINS = '@Desktop Commander Remote Mcp @DevSpace';
  // Match ONLY standalone header lines so inline quoted capsules in prose are never stripped
  const LEADING_MCP_LINE_RE = /^[ \t]*@Desktop Commander Remote Mcp[ \t]+@DevSpace[ \t]*(?:\r?\n|$)/i;
  const LEADING_DIRECTIVE_LINE_RE = /^[ \t]*\[CODEX_ROUTE_DIRECTIVE\b[^\]]*\][ \t]*(?:\r?\n|$)/i;
  const SEND_LABEL_RE = /^(发送|发送消息|Send|Send message)$/i;
  const WORKTREE_ID = /^wt_[a-f0-9]{32}$/;
  const draftNonce = crypto.randomUUID();
  let navSeq = 0;
  let bindingSeq = 0;
  let pickerSeq = 0;
  let activeKey = null;
  let binding = {value: null, version: null};
  let draftWorktree = 'original';
  let pendingNewWorktree = false;
  let options = new Map();
  let nextOffset = null;
  let pickerStatus = '';
  let invalidSelection = false;

  function conversationKey(path) {
    const app = /^\/app\/([\w-]+)\/?$/.exec(path);
    if (app) return 'conv:app:' + app[1];
    const gem = /^\/gem\/([\w-]+)\/([\w-]+)\/?$/.exec(path);
    if (gem) return 'conv:gem:' + gem[1] + ':' + gem[2];
    return 'draft:' + draftNonce;
  }

  const currentKey = () => conversationKey(location.pathname);

  function sameConversation(origin) {
    return currentKey() === origin.key && navSeq === origin.seq && draftNonce === origin.draftNonce;
  }

  function canRollback(origin, editor, injectedText) {
    return sameConversation(origin) && readEditorRaw(editor) === injectedText;
  }

  function message(type, fields = {}) {
    return new Promise(resolve => {
      try {
        chrome.runtime.sendMessage({type, ...fields}, result => {
          resolve(chrome.runtime.lastError ? {ok: false} : (result || {ok: false}));
        });
      } catch {
        resolve({ok: false});
      }
    });
  }

  function selection() {
    if (activeKey?.startsWith('draft:')) return draftWorktree;
    return pendingNewWorktree ? 'new' : binding.value;
  }

  function renderWorktrees() {
    if (!ui.worktree) return;
    const selected = selection();
    const controls = [
      new Option('请选择工作区', ''),
      new Option('原目录', 'original'),
      new Option('新建隔离工作区', 'new'),
    ];
    for (const [id, row] of options) {
      if (row.status === 'active') controls.push(new Option(row.slug || row.branch_ref || id, id));
    }
    if (WORKTREE_ID.test(selected) && !controls.some(opt => opt.value === selected)) {
      const unavailable = new Option(selected + (invalidSelection ? '（已失效）' : '（等待验证）'), selected);
      unavailable.disabled = true;
      controls.push(unavailable);
    }
    ui.worktree.replaceChildren(...controls);
    ui.worktree.value = selected || '';
    ui.worktreeHint.textContent = !selected
      ? '绑定未恢复 · 请显式选择原目录或工作区'
      : (selected === 'new' ? '单次新建：发送后自动重置，创建完成点刷新再选用' : pickerStatus);
    ui.worktreeMore.hidden = nextOffset === null;
    ui.worktreeSlug.hidden = selected !== 'new';
  }

  async function refreshPicker(offset = 0) {
    const request = ++pickerSeq;
    const key = activeKey;
    const target = selection();
    const valid = () => request === pickerSeq && key === currentKey() && target === selection();
    const response = await message('WCC_WORKTREE_PICKER', {offset});
    if (!valid()) return;
    if (offset === 0) options = new Map();
    nextOffset = response.next_offset ?? null;
    for (const row of response.items || []) {
      if (WORKTREE_ID.test(row.worktree_id)) options.set(row.worktree_id, row);
    }
    pickerStatus = response.ok ? (options.size ? '' : '暂无可复用工作区')
      : ({unsupported: 'Viewer 尚未提供工作区接口', offline: 'Viewer 离线'}[response.reason] || '工作区列表暂不可用');
    invalidSelection = false;
    if (WORKTREE_ID.test(target) && !options.has(target)) {
      const current = await message('WCC_WORKTREE_PICKER', {id: target});
      if (!valid()) return;
      const row = current.items?.find(item => item.worktree_id === target);
      if (row?.status === 'active') options.set(target, row);
      else if (current.ok) {
        invalidSelection = true;
        pickerStatus = '所选工作区已失效 · 请重新选择';
      }
    }
    renderWorktrees();
  }

  async function restoreBinding() {
    const key = activeKey;
    const request = ++bindingSeq;
    if (!key.startsWith('draft:')) {
      const data = await message('WCC_WORKTREE_GET', {key});
      if (request !== bindingSeq || key !== currentKey()) return;
      binding = data.ok ? data : {value: null, version: null};
    }
    renderWorktrees();
    void refreshPicker();
  }

  function syncNavigation() {
    const key = currentKey();
    if (activeKey === key) return false;
    const changed = activeKey !== null;
    activeKey = key;
    navSeq++;
    pickerSeq++;
    binding = {value: null, version: null};
    options = new Map();
    invalidSelection = false;
    nextOffset = null;
    if (changed) {
      draftWorktree = 'original';
      pendingNewWorktree = false;
      if (ui.worktreeSlug) ui.worktreeSlug.value = '';
      if (state.armed) {
        state.armed = false;
        state.armedHref = null;
        renderState();
        setFooter('已切换对话，请确认工作区后再激活 Codex');
      }
    }
    renderWorktrees();
    void restoreBinding();
    return changed;
  }

  async function chooseWorktree(value) {
    syncNavigation();
    const key = activeKey;
    const sequence = navSeq;
    if (!value) return;
    if (key.startsWith('draft:')) {
      draftWorktree = value;
      renderWorktrees();
      void refreshPicker();
      return;
    }
    if (value === 'new') {
      pendingNewWorktree = true;
      renderWorktrees();
      return;
    }
    pendingNewWorktree = false;
    let version = binding.version;
    binding = {value: null, version};
    const attempt = ++bindingSeq;
    renderWorktrees();
    if (!version) {
      const current = await message('WCC_WORKTREE_GET', {key});
      if (current.ok) version = current.version;
    }
    if (key !== currentKey() || sequence !== navSeq || attempt !== bindingSeq) return;
    const saved = version && await message('WCC_WORKTREE_SET', {key, value, version});
    if (key !== currentKey() || sequence !== navSeq) return;
    if (saved?.ok) binding = saved;
    else {
      const latest = await message('WCC_WORKTREE_GET', {key});
      if (key !== currentKey() || sequence !== navSeq) return;
      binding = {value: null, version: latest.version || null};
    }
    renderWorktrees();
    void refreshPicker();
  }

  const MODELS = [
    { id: 'gpt-6.2-sol', quick: true, maxUltra: true },
    { id: 'gpt-6.2-astra', quick: true, maxUltra: true },
    { id: 'gpt-6.1-terra', quick: true, maxUltra: true },
    { id: 'gpt-6.1-sol', quick: false, maxUltra: true },
    { id: 'gpt-6-astra', quick: false, maxUltra: true },
    { id: 'gpt-6-sol', quick: false, maxUltra: true },
    { id: 'gpt-6-luna', quick: true, maxUltra: false },
    { id: 'gpt-5.6-luna', quick: false, maxUltra: false },
  ];

  const EFFORTS = ['low', 'medium', 'high', 'xhigh', 'max', 'ultra'];

  const CHANNELS = [
    { id: 'auto', label: '自动路由' },
    { id: 'manual_mcp', label: '量化沙盒' },
    { id: 'win', label: 'Windows CLI' },
    { id: 'wsl', label: 'WSL2 CLI' },
  ];

  const DEADLINES = [
    { sec: 900, label: '15分钟' },
    { sec: 1800, label: '30分钟' },
    { sec: 3600, label: '60分钟' },
  ];

  const state = {
    model: 'gpt-6.2-sol',
    effort: 'high',
    channel: 'auto',
    deadline: 3600,
    geminiAttachMcp: true,
    strictGate: true,
    armed: false,
    armedHref: null,
    collapsed: false,
    injecting: false,
    pendingCancel: null,
  };

  function getModelMeta(modelId) {
    return MODELS.find((m) => m.id === modelId) || MODELS[0];
  }

  function channelLabel(channelId) {
    return (CHANNELS.find((c) => c.id === channelId) || CHANNELS[0]).label;
  }

  function generateRequestId(worktree = null) {
    const ts = Date.now().toString(36);
    const rand = Math.random().toString(36).slice(2, 6);
    return `wcc_${worktree ? 'wt_' : ''}${ts}_${rand || '0'}`;
  }

  function buildDirective(reqId, worktree = null) {
    const gatePart = state.strictGate ? ' gate=strict' : '';
    const id = reqId || generateRequestId(worktree);
    if (id.startsWith('wcc_wt_') !== Boolean(worktree)) throw new Error('Unpaired worktree selector');
    return `[CODEX_ROUTE_DIRECTIVE model=${state.model} effort=${state.effort} channel=${state.channel} deadline=${state.deadline}${gatePart} req=${id}${worktree ? ' wt=' + worktree : ''}]`;
  }

  function captureRawUserPrompt(reqId, cleanBody) {
    if (!reqId || !cleanBody) return;
    try {
      if (!chrome?.runtime?.id || !chrome?.runtime?.sendMessage) return;
      chrome.runtime.sendMessage({
        type: 'WCC_CAPTURE_PROMPT',
        payload: {
          request_id: reqId,
          raw_prompt: cleanBody,
          model: state.model,
          effort: state.effort,
          channel: state.channel,
          deadline: state.deadline,
          source_ui: 'chrome_extension',
        },
      }, () => { void chrome.runtime.lastError; });
    } catch {
      // Best-effort local audit capture; never block chat submission
    }
  }

  function stripLeadingHeaders(text) {
    let s = (text || '').replace(/^(?:[ \t]*\r?\n)+/, '');
    let changed = true;
    while (changed) {
      changed = false;
      if (LEADING_MCP_LINE_RE.test(s)) {
        s = s.replace(LEADING_MCP_LINE_RE, '').replace(/^(?:[ \t]*\r?\n)+/, '');
        changed = true;
      }
      if (LEADING_DIRECTIVE_LINE_RE.test(s)) {
        s = s.replace(LEADING_DIRECTIVE_LINE_RE, '').replace(/^(?:[ \t]*\r?\n)+/, '');
        changed = true;
      }
    }
    return s;
  }

  function buildPayload(rawText, useCodex, reqId, worktree) {
    const body = stripLeadingHeaders(rawText).trim();
    const parts = [];
    const needMcp = useCodex || state.geminiAttachMcp;
    if (needMcp) {
      parts.push(MCP_PLUGINS);
    }
    if (useCodex) {
      parts.push(buildDirective(reqId, worktree));
    }
    parts.push(body);
    return parts.join('\n');
  }

  function savePrefs() {
    try {
      if (!chrome?.runtime?.id || !chrome?.storage?.local) return;
      chrome.storage.local.set({
        [STORAGE_KEY]: {
          model: state.model,
          effort: state.effort,
          channel: state.channel,
          deadline: state.deadline,
          geminiAttachMcp: state.geminiAttachMcp,
          strictGate: state.strictGate,
          strictGateDefaultV2: true,
          collapsed: state.collapsed,
        },
      });
    } catch {
      // Ignore Extension context invalidated on hot-reload before page refresh
    }
  }

  function loadPrefs(cb) {
    try {
      if (!chrome?.runtime?.id || !chrome?.storage?.local) return cb();
      chrome.storage.local.get([STORAGE_KEY], (res) => {
        const saved = res?.[STORAGE_KEY];
        if (saved && typeof saved === 'object') {
          if (MODELS.some((m) => m.id === saved.model)) state.model = saved.model;
          if (EFFORTS.includes(saved.effort)) state.effort = saved.effort;
          if (CHANNELS.some((c) => c.id === saved.channel)) state.channel = saved.channel;
          if (DEADLINES.some((d) => d.sec === saved.deadline)) state.deadline = saved.deadline;
          if (typeof saved.geminiAttachMcp === 'boolean') state.geminiAttachMcp = saved.geminiAttachMcp;
          if (saved.strictGateDefaultV2 === true && typeof saved.strictGate === 'boolean') {
            state.strictGate = saved.strictGate;
          }
          if (typeof saved.collapsed === 'boolean') state.collapsed = saved.collapsed;
          if (!getModelMeta(state.model).maxUltra && state.effort === 'ultra') {
            state.effort = 'max';
          }
        }
        cb();
      });
    } catch {
      cb();
    }
  }

  function listGeminiEditors() {
    const root = document.getElementById(ROOT_ID);
    return [...document.querySelectorAll('[contenteditable="true"], textarea')].filter((el) => {
      if (root && root.contains(el)) return false;
      const rect = el.getBoundingClientRect();
      return rect.width > 80 && rect.height > 16;
    });
  }

  function findGeminiEditor() {
    const candidates = listGeminiEditors();
    if (!candidates.length) return null;
    candidates.sort((a, b) => b.getBoundingClientRect().bottom - a.getBoundingClientRect().bottom);
    return candidates[0];
  }

  function readEditorRaw(editor) {
    if (!editor) return '';
    if (editor.tagName === 'TEXTAREA' || editor.tagName === 'INPUT') {
      return editor.value || '';
    }
    return (editor.innerText || editor.textContent || '').replace(/\u200b/g, '');
  }

  function readEditorText(editor) {
    return readEditorRaw(editor).trim();
  }

  function normText(s) {
    // Gemini's rich editor turns each newline into a <p> paragraph, so innerText
    // reads "\n\n" between lines; collapse consecutive blank lines for comparison.
    return (s || '')
      .replace(/\r\n/g, '\n')
      .replace(/[\u200b\ufeff]/g, '')
      .replace(/[^\S\n]+/gu, ' ')
      .replace(/ *\n(?: *\n)* */g, '\n')
      .trim();
  }

  function writeEditorText(editor, text) {
    const prevRaw = readEditorRaw(editor);
    editor.focus();
    if (editor.tagName === 'TEXTAREA' || editor.tagName === 'INPUT') {
      editor.value = text;
      editor.dispatchEvent(new Event('input', { bubbles: true }));
      return normText(readEditorRaw(editor)) === normText(text);
    }
    const sel = window.getSelection();
    const range = document.createRange();
    range.selectNodeContents(editor);
    sel.removeAllRanges();
    sel.addRange(range);
    const inserted = text === ''
      ? document.execCommand('delete', false)
      : document.execCommand('insertText', false, text);
    const after = readEditorRaw(editor);
    if (normText(after) !== normText(text) && (!inserted || !after.trim())) {
      // Restore exact previous raw text (preserving leading/trailing whitespace)
      editor.textContent = prevRaw;
      editor.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertText', data: prevRaw }));
      return false;
    }
    if (normText(after) !== normText(text)) {
      editor.textContent = prevRaw;
      editor.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertText', data: prevRaw }));
      return false;
    }
    editor.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertText', data: text }));
    return true;
  }

  function forceRestoreEditor(editor, rawText) {
    if (!editor || !document.contains(editor)) return;
    if (editor.tagName === 'TEXTAREA' || editor.tagName === 'INPUT') {
      editor.value = rawText;
      editor.dispatchEvent(new Event('input', { bubbles: true }));
      return;
    }
    if (!writeEditorText(editor, rawText)) {
      editor.textContent = rawText;
      editor.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertText', data: rawText }));
    }
  }

  function findSendButtonForEditor(editor) {
    const root = document.getElementById(ROOT_ID);
    const isSendBtn = (btn) => {
      if (root && root.contains(btn)) return false;
      if (btn.disabled || btn.getAttribute('aria-disabled') === 'true') return false;
      const rect = btn.getBoundingClientRect();
      if (rect.width === 0 || rect.height === 0) return false;
      const label = (btn.getAttribute('aria-label') || btn.textContent || '').trim();
      return SEND_LABEL_RE.test(label);
    };

    // Walk up container hierarchy while ensuring we do not cross into a parent that contains other editors
    const allEditors = listGeminiEditors();
    let scope = editor?.parentElement;
    for (let depth = 0; scope && depth < 10; depth += 1) {
      const containsOtherEditor = allEditors.some((other) => other !== editor && scope.contains(other));
      if (containsOtherEditor) break;
      const scoped = [...scope.querySelectorAll('button')].filter(isSendBtn);
      if (scoped.length) {
        scoped.sort((a, b) => b.getBoundingClientRect().bottom - a.getBoundingClientRect().bottom);
        return scoped[0];
      }
      scope = scope.parentElement;
    }

    // Only allow page-wide fallback when there is strictly a single Gemini editor on page
    if (allEditors.length === 1) {
      const buttons = [...document.querySelectorAll('button')].filter(isSendBtn);
      if (buttons.length) {
        buttons.sort((a, b) => b.getBoundingClientRect().bottom - a.getBoundingClientRect().bottom);
        return buttons[0];
      }
    }
    return null;
  }

  function clickSendWithRetry(editor, isCurrent, onDone) {
    let attempts = 0;
    let timerId = null;
    let finished = false;

    const finish = (ok, reason) => {
      if (finished) return;
      finished = true;
      if (timerId !== null) clearTimeout(timerId);
      state.pendingCancel = null;
      onDone(ok, reason);
    };

    state.pendingCancel = (reason) => finish(false, reason || 'cancelled');

    const tick = () => {
      if (finished) return;
      if (!isCurrent() || !document.contains(editor)) {
        finish(false, 'conversation_changed');
        return;
      }
      const btn = findSendButtonForEditor(editor);
      if (btn) {
        // Programmatic click allowed through our interceptor via state.injecting
        btn.click();
        finish(true, 'clicked');
        return;
      }
      attempts += 1;
      if (attempts >= 16) {
        finish(false, 'send_button_not_found');
        return;
      }
      timerId = setTimeout(tick, 50);
    };
    timerId = setTimeout(tick, 40);
  }

  let ui = {};

  function setFooter(msg) {
    if (ui.footer) ui.footer.textContent = msg;
  }

  function renderState() {
    const meta = getModelMeta(state.model);
    if (!meta.maxUltra && state.effort === 'ultra') {
      state.effort = 'max';
    }

    ui.root.classList.toggle('collapsed', state.collapsed);
    ui.toggle.classList.toggle('armed', state.armed);
    ui.toggle.textContent = state.armed ? '⚡ Codex 已激活' : 'Codex 指挥台';

    if (state.armed) {
      ui.status.className = 'wcc-status armed';
      const gateTag = state.strictGate ? ' · 程序化门禁' : '';
      ui.statusText.textContent = `下条主输入将派给 Codex（${state.model} · ${state.effort} · ${channelLabel(state.channel)}${gateTag}，强制附带本地 MCP），发送确认后自动恢复 Gemini`;
      ui.armBtn.className = 'wcc-btn-arm armed';
      ui.armBtn.textContent = '取消激活（恢复原生输入走 Gemini）';
    } else {
      ui.status.className = 'wcc-status normal';
      ui.statusText.textContent = state.geminiAttachMcp
        ? '原生输入框默认：问 Gemini（自动附带本地 MCP，不调 Codex）'
        : '原生输入框默认：问 Gemini（纯聊天不附带插件，不调 Codex）';
      ui.armBtn.className = 'wcc-btn-arm';
      ui.armBtn.textContent = '⚡ 为下一条主输入激活派给 Codex';
    }

    ui.modelSelect.value = state.model;
    ui.geminiMcpCheck.checked = state.geminiAttachMcp;
    ui.strictGateCheck.checked = state.strictGate;
    for (const btn of ui.quickModelBtns) {
      btn.classList.toggle('active', btn.dataset.model === state.model);
    }
    for (const btn of ui.effortBtns) {
      const eff = btn.dataset.effort;
      btn.disabled = eff === 'ultra' && !meta.maxUltra;
      btn.classList.toggle('active', eff === state.effort);
    }
    for (const btn of ui.channelBtns) {
      btn.classList.toggle('active', btn.dataset.channel === state.channel);
    }
    for (const btn of ui.deadlineBtns) {
      btn.classList.toggle('active', Number(btn.dataset.deadline) === state.deadline);
    }
  }

  function interceptMainSubmit(event) {
    // Block duplicate user submits while an injection/retry is in flight
    if (state.injecting) {
      if (event.isTrusted) {
        event.preventDefault();
        event.stopPropagation();
        event.stopImmediatePropagation();
      }
      return;
    }
    const wasArmed = state.armed;
    const navigated = syncNavigation();
    if (wasArmed && (navigated || (state.armedHref && location.pathname !== state.armedHref))) {
      state.armed = false;
      state.armedHref = null;
      renderState();
      setFooter('检测到已切换对话，已自动取消 Codex 激活并保留草稿未发送（请确认目标对话后再发）');
      event.preventDefault();
      event.stopPropagation();
      event.stopImmediatePropagation();
      return;
    }
    const useCodex = state.armed;
    const editor = findGeminiEditor();
    if (!editor) return;
    const originalRaw = readEditorRaw(editor);
    const originalTrim = originalRaw.trim();
    if (!originalTrim) return;

    const hasStaleLeadingHeader = stripLeadingHeaders(originalTrim) !== originalTrim;
    if (!useCodex && !state.geminiAttachMcp && !hasStaleLeadingHeader) return;

    const selected = selection();
    const isolated = selected && selected !== 'original' ? selected : null;
    const slug = ui.worktreeSlug?.value.trim() || '';
    const reason = !selected ? '绑定未恢复 · 请显式选择原目录或工作区'
      : (invalidSelection ? '所选工作区已失效 · 请重新选择'
        : (isolated && ['manual_mcp', 'wsl'].includes(state.channel) ? '隔离工作区需要 Windows CLI 通道'
          : (isolated === 'new' && slug && !/^[A-Za-z0-9_-]{1,32}$/.test(slug) ? '工作区名称格式无效' : '')));
    if (useCodex && reason) {
      event.preventDefault();
      event.stopPropagation();
      event.stopImmediatePropagation();
      setFooter(reason);
      return;
    }
    const target = isolated === 'new' && slug ? 'new:' + slug : isolated;
    const reqId = useCodex ? generateRequestId(target) : null;
    const payload = buildPayload(originalRaw, useCodex, reqId, target);
    if (!useCodex && normText(payload) === normText(originalRaw)) return;

    event.preventDefault();
    event.stopPropagation();
    event.stopImmediatePropagation();

    const origin = {key: currentKey(), seq: navSeq, draftNonce};
    const cleanBodyRaw = stripLeadingHeaders(originalRaw);
    state.injecting = true;
    if (!writeEditorText(editor, payload)) {
      state.injecting = false;
      setFooter('注入路由胶囊失败，已保留原草稿且未发送');
      return;
    }

    const injectedText = readEditorRaw(editor);
    clickSendWithRetry(editor, () => sameConversation(origin) && (!useCodex || selection() === selected)
      && readEditorRaw(editor) === injectedText, (ok, reason) => {
      state.injecting = false;
      if (ok) {
        if (useCodex) {
          captureRawUserPrompt(reqId, cleanBodyRaw.trim());
          state.armed = false;
          state.armedHref = null;
          if (selected === 'new') {
            pendingNewWorktree = false;
            if (activeKey?.startsWith('draft:')) draftWorktree = 'original';
            if (ui.worktreeSlug) ui.worktreeSlug.value = '';
            renderWorktrees();
            void refreshPicker();
          }
          renderState();
          setFooter(`已注入胶囊并提交发送（${state.model} · ${state.effort} · ${channelLabel(state.channel)}，待 Gemini 确认派单），主输入框已恢复 Gemini 模式`);
        } else {
          setFooter(state.geminiAttachMcp
            ? '已为普通 Gemini 聊天附带本地 MCP 并提交发送'
            : '已清理残留路由头并按纯聊天提交给 Gemini');
        }
      } else {
        if (canRollback(origin, editor, injectedText)) forceRestoreEditor(editor, originalRaw);
        setFooter(reason === 'conversation_changed'
          ? '对话、工作区或草稿已变化，已中止提交'
          : (reason === 'disarmed'
            ? '已取消激活，中止发送并清理胶囊'
            : '发送未触发，已回滚清理胶囊并保留原草稿'));
      }
    });
  }

  function bindMainInputInterceptors() {
    document.addEventListener('keydown', (event) => {
      if (event.key !== 'Enter' || event.shiftKey || event.ctrlKey || event.altKey || event.metaKey || event.isComposing) {
        return;
      }
      const root = document.getElementById(ROOT_ID);
      if (root && root.contains(event.target)) return;
      const editor = findGeminiEditor();
      if (!editor) return;
      if (event.target === editor || editor.contains(event.target)) {
        interceptMainSubmit(event);
      }
    }, true);

    document.addEventListener('click', (event) => {
      const root = document.getElementById(ROOT_ID);
      if (root && root.contains(event.target)) return;
      const btn = event.target?.closest?.('button');
      if (!btn) return;
      const editor = findGeminiEditor();
      if (!editor) return;
      const scopedBtn = findSendButtonForEditor(editor);
      if (scopedBtn && btn === scopedBtn) {
        interceptMainSubmit(event);
      }
    }, true);
  }

  function mountUI() {
    if (document.getElementById(ROOT_ID)) return;

    const toggle = document.createElement('button');
    toggle.id = TOGGLE_ID;
    toggle.type = 'button';
    toggle.addEventListener('click', () => {
      state.collapsed = !state.collapsed;
      savePrefs();
      renderState();
    });

    const root = document.createElement('aside');
    root.id = ROOT_ID;
    root.innerHTML = `
      <div class="wcc-header">
        <div class="wcc-title">
          <span>Codex 指挥台</span>
          <span class="wcc-badge">Web MCP</span>
        </div>
        <button type="button" class="wcc-close" title="收起面板">✕</button>
      </div>
      <div class="wcc-body">
        <div class="wcc-status normal">
          <span class="wcc-dot"></span>
          <span class="wcc-status-text"></span>
        </div>

        <div class="wcc-card">
          <p class="wcc-section-title">1. 模型与推理参数</p>
          <div>
            <label class="wcc-label" for="wcc-model-select">Codex 模型</label>
            <select id="wcc-model-select" class="wcc-select"></select>
          </div>
          <div class="wcc-pill-row" id="wcc-quick-models"></div>
          <div>
            <span class="wcc-label">推理强度 (Effort)</span>
            <div class="wcc-pill-row" id="wcc-efforts"></div>
          </div>
          <div>
            <span class="wcc-label">执行通道</span>
            <div class="wcc-pill-row" id="wcc-channels"></div>
          </div>
          <div>
            <span class="wcc-label">超时上限</span>
            <div class="wcc-pill-row" id="wcc-deadlines"></div>
          </div>
          <p class="wcc-hint">派给 Codex 时强制附带 @Desktop Commander Remote Mcp 与 @DevSpace。</p>
          <label class="wcc-check-row" title="普通 Gemini 聊天（含原生输入框与只走 Gemini）也自动附带本地 MCP 插件">
            <input type="checkbox" id="wcc-gemini-mcp" checked />
            <span>普通 Gemini 聊天也默认附带本地 MCP</span>
          </label>
          <label class="wcc-check-row" title="审稿试点：让 Codex 只输出结构化 P0/P1/P2 与真实复现，由本地 gate_eval.py 确定性判定通过，内部闭环不踢皮球">
            <input type="checkbox" id="wcc-strict-gate" checked />
            <span>启用程序化门禁审稿（Gate 试点）</span>
          </label>
        </div>

        <div class="wcc-card">
          <label class="wcc-label" for="wcc-worktree-select">隔离工作区</label>
          <select class="wcc-select wcc-worktree-select" id="wcc-worktree-select"></select>
          <input class="wcc-select" id="wcc-worktree-slug" aria-label="工作区名称" placeholder="名称（可选）" maxlength="32" hidden />
          <div class="wcc-pill-row">
            <button type="button" class="wcc-pill" id="wcc-worktree-refresh">刷新</button>
            <button type="button" class="wcc-pill" id="wcc-worktree-more" hidden>更多</button>
          </div>
          <p class="wcc-hint" id="wcc-worktree-hint" aria-live="polite"></p>
        </div>

        <div class="wcc-card">
          <p class="wcc-section-title">2. 联动主输入框</p>
          <p class="wcc-hint">点一次激活后，你在 Gemini 原生输入框回车就会强制带 MCP + 路由胶囊派给 Codex，发送确认后自动恢复问 Gemini。</p>
          <button type="button" class="wcc-btn-arm" id="wcc-arm-btn"></button>
        </div>

        <div class="wcc-card wcc-audit-card">
          <p class="wcc-section-title">透明审计 · 指令与原始输出</p>
          <p class="wcc-hint">一键对照查看 Gemini 实际发给 Codex 的指令原文（prompt.txt）与 Codex 实际返回的原始输出。</p>
          <button type="button" class="wcc-btn-audit" id="wcc-open-audit">🔍 查看下发指令与原始输出</button>
        </div>
      </div>
      <div class="wcc-footer" id="wcc-footer">就绪：原生输入框默认走 Gemini 模式</div>
      <button type="button" class="wcc-btn-audit wcc-progress" id="wcc-fill-progress">一键填入“查进度”</button>
    `;

    document.body.append(toggle, root);
    function showStatus(summary) {
      const active = summary?.active;
      const busy = active && (active.running || active.starting || active.queued);
      const last = summary?.lastState;
      toggle.dataset.runStatus = busy ? 'running' : (last === 'succeeded' ? 'done' : (last ? 'failed' : ''));
      toggle.title = busy
        ? `运行中 ${active.running} · 启动中 ${active.starting} · 排队 ${active.queued}`
        : (last ? `最近终态 ${last}` : '');
    }
    chrome.storage.onChanged.addListener((changes, area) => {
      if (area === 'local' && changes.wccWebStatus) showStatus(changes.wccWebStatus.newValue);
    });
    chrome.storage.local.get('wccWebStatus', data => showStatus(data.wccWebStatus));
    root.querySelector('#wcc-fill-progress').addEventListener('click', () => {
      if (state.injecting) return;
      const editor = findGeminiEditor();
      if (!editor) {
        setFooter('未找到 Gemini 编辑器');
        return;
      }
      if (readEditorText(editor).trim()) {
        setFooter('编辑器已有草稿');
        return;
      }
      writeEditorText(editor, '查进度');
    });

    const modelSelect = root.querySelector('#wcc-model-select');
    const quickModelsWrap = root.querySelector('#wcc-quick-models');
    const effortsWrap = root.querySelector('#wcc-efforts');
    const channelsWrap = root.querySelector('#wcc-channels');
    const deadlinesWrap = root.querySelector('#wcc-deadlines');
    const geminiMcpCheck = root.querySelector('#wcc-gemini-mcp');
    const strictGateCheck = root.querySelector('#wcc-strict-gate');

    for (const m of MODELS) {
      modelSelect.add(new Option(m.id, m.id));
    }
    modelSelect.addEventListener('change', () => {
      state.model = modelSelect.value;
      savePrefs();
      renderState();
    });

    geminiMcpCheck.addEventListener('change', () => {
      state.geminiAttachMcp = geminiMcpCheck.checked;
      savePrefs();
      renderState();
    });

    strictGateCheck.addEventListener('change', () => {
      state.strictGate = strictGateCheck.checked;
      savePrefs();
      renderState();
    });

    const quickModelBtns = [];
    for (const m of MODELS.filter((x) => x.quick)) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'wcc-pill';
      btn.dataset.model = m.id;
      btn.textContent = m.id;
      btn.addEventListener('click', () => {
        state.model = m.id;
        savePrefs();
        renderState();
      });
      quickModelsWrap.append(btn);
      quickModelBtns.push(btn);
    }

    const effortBtns = [];
    for (const eff of EFFORTS) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'wcc-pill';
      btn.dataset.effort = eff;
      btn.textContent = eff;
      btn.addEventListener('click', () => {
        state.effort = eff;
        savePrefs();
        renderState();
      });
      effortsWrap.append(btn);
      effortBtns.push(btn);
    }

    const channelBtns = [];
    for (const ch of CHANNELS) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'wcc-pill';
      btn.dataset.channel = ch.id;
      btn.textContent = ch.label;
      btn.addEventListener('click', () => {
        state.channel = ch.id;
        savePrefs();
        renderState();
      });
      channelsWrap.append(btn);
      channelBtns.push(btn);
    }

    const deadlineBtns = [];
    for (const dl of DEADLINES) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'wcc-pill';
      btn.dataset.deadline = String(dl.sec);
      btn.textContent = dl.label;
      btn.addEventListener('click', () => {
        state.deadline = dl.sec;
        savePrefs();
        renderState();
      });
      deadlinesWrap.append(btn);
      deadlineBtns.push(btn);
    }

    root.querySelector('.wcc-close').addEventListener('click', () => {
      state.collapsed = true;
      savePrefs();
      renderState();
    });

    const armBtn = root.querySelector('#wcc-arm-btn');
    armBtn.addEventListener('click', () => {
      state.armed = !state.armed;
      state.armedHref = state.armed ? location.pathname : null;
      if (!state.armed && typeof state.pendingCancel === 'function') {
        state.pendingCancel('disarmed');
      }
      renderState();
      setFooter(state.armed
        ? '已激活：现在直接去原生输入框输入并回车即可派给 Codex（强制带本地 MCP）'
        : '已取消激活：原生输入框恢复默认 Gemini 模式');
    });

    const auditBtn = root.querySelector('#wcc-open-audit');
    auditBtn.addEventListener('click', () => {
      window.open('http://127.0.0.1:18765/web', '_blank', 'noopener');
      setFooter('已打开网页端透明审计面板（127.0.0.1:18765/web）');
    });

    ui = {
      root,
      toggle,
      status: root.querySelector('.wcc-status'),
      statusText: root.querySelector('.wcc-status-text'),
      modelSelect,
      geminiMcpCheck,
      strictGateCheck,
      quickModelBtns,
      effortBtns,
      channelBtns,
      deadlineBtns,
      armBtn,
      footer: root.querySelector('#wcc-footer'),
      worktree: root.querySelector('#wcc-worktree-select'),
      worktreeSlug: root.querySelector('#wcc-worktree-slug'),
      worktreeHint: root.querySelector('#wcc-worktree-hint'),
      worktreeMore: root.querySelector('#wcc-worktree-more'),
    };

    ui.worktree.addEventListener('change', () => void chooseWorktree(ui.worktree.value));
    root.querySelector('#wcc-worktree-refresh').addEventListener('click', () => void restoreBinding());
    ui.worktreeMore.addEventListener('click', () => void refreshPicker(nextOffset));
    renderState();
    syncNavigation();
  }

  chrome.runtime.onMessage.addListener((update, sender) => {
    if (sender.id === chrome.runtime.id && update?.type === 'WCC_WORKTREE_NAV') syncNavigation();
  });
  chrome.storage.onChanged.addListener((changes, area) => {
    const update = changes.wccConvWorktrees;
    if (area !== 'local' || !activeKey?.startsWith('conv:') || !update) return;
    const oldEntry = update.oldValue?.entries?.[activeKey];
    const newEntry = update.newValue?.entries?.[activeKey];
    if (oldEntry?.version !== newEntry?.version) {
      binding = {value: null, version: null};
      renderWorktrees();
      void restoreBinding();
    }
  });
  document.addEventListener('visibilitychange', syncNavigation);
  window.addEventListener('focus', syncNavigation);
  loadPrefs(() => {
    mountUI();
    bindMainInputInterceptors();
  });
})();
