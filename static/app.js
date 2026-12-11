const PAGE_ORIGIN = location.pathname.startsWith('/web')
  ? 'web'
  : (location.pathname.startsWith('/desktop') ? 'desktop' : 'all');

(() => {
  const titleEl = document.getElementById('brand-title');
  const subEl = document.getElementById('brand-sub');
  if (PAGE_ORIGIN === 'web') {
    document.title = '🌐 Gemini 网页端 · Codex 审计台';
    titleEl.textContent = '🌐 Gemini 网页端 · Codex 审计';
    subEl.textContent = '仅展示 Chrome 网页端派发记录 · 100% 原始文件直读';
  } else if (PAGE_ORIGIN === 'desktop') {
    document.title = '🖥️ Antigravity 桌面端 · Codex 审计台';
    titleEl.textContent = '🖥️ Antigravity 桌面端 · Codex 审计';
    subEl.textContent = '仅展示本地桌面端派发记录 · 100% 原始文件直读';
  }
  document.querySelectorAll('#origin-nav .pill').forEach(a => {
    a.classList.toggle('active', a.dataset.origin === PAGE_ORIGIN);
  });
})();

const state = {
  runs: [],
  filterSource: 'all',
  query: '',
  selectedKey: null,
  detailRequest: 0,
  groupChains: false,
  cancelling: new Set(),
  detail: null,
  outputTab: 'report',
  stacked: false,
  wrap: true,
  expandList: false,
  userPromptCollapsed: false,
};
const CANCEL_TOKEN = document.querySelector('meta[name="wcc-csrf-token"]')?.content || '';

const elList = document.getElementById('run-list');
const elSearch = document.getElementById('search-input');
const elDetailTitle = document.getElementById('detail-title');
const elDetailSub = document.getElementById('detail-sub');
const elCancel = document.getElementById('btn-cancel');
const elUserBox = document.getElementById('user-prompt-box');
const elUserHint = document.getElementById('user-prompt-hint');
const elUserStats = document.getElementById('user-prompt-stats');
const elUserContent = document.getElementById('user-prompt-content');
const elBtnToggleUser = document.getElementById('btn-toggle-user-prompt');
const elPromptPath = document.getElementById('prompt-path');
const elPromptStats = document.getElementById('prompt-stats');
const elPromptContent = document.getElementById('prompt-content');
const elOutputPath = document.getElementById('output-path');
const elOutputStats = document.getElementById('output-stats');
const elOutputContent = document.getElementById('output-content');
const elSplit = document.getElementById('split-view');
const elToast = document.getElementById('toast');

function showToast(msg) {
  elToast.textContent = msg;
  elToast.classList.add('show');
  clearTimeout(showToast._t);
  showToast._t = setTimeout(() => elToast.classList.remove('show'), 1800);
}

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

function fmtStats(text, bytes, truncated) {
  if (!text) return '0 字';
  const lines = text.split('\n').length;
  const kb = (bytes / 1024).toFixed(1);
  return `${text.length.toLocaleString()} 字 · ${lines} 行 · ${kb} KB${truncated ? ' (已截断)' : ''}`;
}

function stateBadge(st) {
  const safe = esc(st || 'unknown');
  const cls = ['succeeded','running','starting','failed','timed_out','cancelled','finished_unverified','recorded'].includes(st) ? `st-${st}` : 'st-unknown';
  return `<span class="badge ${cls}">${safe}</span>`;
}

function outputBadge(run) {
  return run.output_silent ? '<span class="badge output-silent">输出静默 ≥10 分钟</span>' : '';
}

function stageBadge(run) {
  const idx = Number(run.split_index || 0);
  const total = Number(run.split_total || 0);
  const stage = run.stage_label || '';
  if (total > 1 && idx > 0) {
    const text = stage ? `拆分第 ${idx}/${total} 轮 · ${stage}` : `拆分第 ${idx}/${total} 轮`;
    return `<span class="stage-pill">${esc(text)}</span>`;
  }
  if (stage) {
    return `<span class="stage-pill-single">${esc(stage)}</span>`;
  }
  return '';
}

function filteredRuns() {
  const q = state.query.trim().toLowerCase();
  return state.runs.filter(r => {
    if (state.filterSource !== 'all' && r.source !== state.filterSource) return false;
    if (!q) return true;
    return [r.id, r.cwd, r.model, r.effort, r.state, r.preview, r.request_id, r.stage_label, r.prompt_headline, r.worktree_id]
      .some(v => String(v || '').toLowerCase().includes(q));
  });
}

function renderList() {
  const list = filteredRuns();
  if (!list.length) {
    elList.innerHTML = '<div class="empty-state">没有匹配的 Codex 任务记录</div>';
    return;
  }
  const renderRun = r => {
    const key = `${r.source}:${r.id}`;
    const sel = key === state.selectedKey ? ' selected' : '';
    const dur = r.elapsed_sec != null ? `${r.elapsed_sec}s` : '—';
    const modelTag = r.model ? `${r.model}${r.effort ? '·' + r.effort : ''}` : r.channel;
    const tagHtml = r.preview_kind === 'browser'
      ? '<span class="preview-tag preview-tag-browser">原版直采</span>'
      : (r.preview_kind === 'user'
        ? '<span class="preview-tag preview-tag-user">我的原话</span>'
        : '<span class="preview-tag preview-tag-codex">下发指令</span>');
    const stageHtml = stageBadge(r);
    const subPromptHtml = (r.preview_kind !== 'codex' && r.prompt_headline)
      ? `<div class="run-sub-prompt" title="${esc(r.prompt_headline)}">↳ 内部下发：${esc(r.prompt_headline)}</div>`
      : '';
    return `
      <div class="run-item${sel}" data-key="${esc(key)}">
        <div class="run-top">
          <span class="run-id" title="${esc(r.id)}">${esc(r.id)}</span>
          ${stateBadge(r.state)} ${outputBadge(r)}
        </div>
        ${stageHtml ? `<div class="run-stage-row">${stageHtml}</div>` : ''}
        <div class="run-meta">
          <span>${esc(r.source_label)}</span>
          <span>${esc(modelTag)}</span>
          <span>${esc(dur)}</span>
          <span>${esc(r.created_at)}</span>
        </div>
        ${subPromptHtml}
        <div class="run-preview" title="${esc(r.preview || '')}">${tagHtml}${esc(r.preview || '(无指令预览)')}</div>
      </div>
    `;
  };
  if (!state.groupChains) {
    elList.innerHTML = list.map(renderRun).join('');
    return;
  }
  const groups = new Map();
  for (const run of list) {
    if (!groups.has(run.chain_key)) groups.set(run.chain_key, []);
    groups.get(run.chain_key).push(run);
  }
  elList.innerHTML = Array.from(groups, ([key, runs]) => {
    const first = runs[0];
    const link = first.worktree_id
      ? ` <a href="?wt=${encodeURIComponent(first.worktree_id)}">${esc(first.worktree_id)}</a>` : '';
    return `<section><div class="chain-heading">${esc(first.chain_label || key)}${link}</div>${runs.map(renderRun).join('')}</section>`;
  }).join('');
}

function renderOutputTab() {
  const d = state.detail;
  if (!d) return;
  document.querySelectorAll('#output-tabs .tab-btn').forEach(b => {
    b.classList.toggle('active', b.dataset.tab === state.outputTab);
  });
  if (state.outputTab === 'report') {
    elOutputPath.textContent = `文件路径：${d.report_path}`;
    if (d.report_exists) {
      elOutputStats.textContent = fmtStats(d.report_text, d.report_bytes, d.report_truncated);
      elOutputContent.textContent = d.report_text;
    } else if (d.state === 'running' || d.state === 'starting') {
      elOutputStats.textContent = '执行中...';
      elOutputContent.textContent = '（任务仍在运行中，codex_report.md 尚未生成。可点击上方「实时流 (stdout)」查看 Codex 正在输出的原始日志。）';
    } else {
      elOutputStats.textContent = '无报告文件';
      elOutputContent.textContent = '（该任务未生成 codex_report.md，可能已取消或中途异常。可切换到上方「实时流 (stdout)」或「错误流 (stderr)」查看原始记录。）';
    }
  } else if (state.outputTab === 'stdout') {
    elOutputPath.textContent = `文件路径：${d.stdout_path}`;
    elOutputStats.textContent = fmtStats(d.stdout_text, d.stdout_bytes, d.stdout_truncated);
    elOutputContent.textContent = d.stdout_text || '（stdout 为空）';
  } else {
    elOutputPath.textContent = `文件路径：${d.stderr_path}`;
    elOutputStats.textContent = fmtStats(d.stderr_text, d.stderr_bytes, d.stderr_truncated);
    elOutputContent.textContent = d.stderr_text || '（stderr 为空）';
  }
}

function renderDetail() {
  const d = state.detail;
  if (!d) return;
  const listMatch = state.runs.find(r => `${r.source}:${r.id}` === `${d.source}:${d.id}`);
  const stageHtml = listMatch ? stageBadge(listMatch) : '';
  elDetailTitle.innerHTML = `<span>${esc(d.id)}</span> ${stageHtml} ${stateBadge(d.state)} ${outputBadge(d)}`;
  const elapsed = d.elapsed_sec ?? d.status_detail?.duration_sec;
  const dur = elapsed != null ? `${elapsed}s` : '—';
  renderCancel();
  const sha = d.prompt_sha256 ? d.prompt_sha256.slice(0, 12) : '—';
  elDetailSub.innerHTML = `
    <span>通道: <strong>${esc(d.source_label)} / ${esc(d.channel)}</strong></span>
    <span>模型: <strong>${esc(d.model || '—')} ${esc(d.effort || '')}</strong></span>
    <span>耗时: <strong>${esc(dur)}</strong></span>
    <span>创建: <strong>${esc(d.created_at || '—')}</strong></span>
    <span>工作目录: <strong>${esc(d.cwd || '—')}</strong></span>
    ${d.worktree_id ? `<a href="?wt=${encodeURIComponent(d.worktree_id)}">${esc(d.worktree_id)}</a>` : ''}
    <span>指令 SHA256: <strong>${esc(sha)}</strong></span>
  `;
  elPromptPath.textContent = `文件路径：${d.prompt_path}`;
  if (d.prompt_text) {
    elPromptStats.textContent = fmtStats(d.prompt_text, d.prompt_bytes, d.prompt_truncated);
    elPromptContent.textContent = d.prompt_text;
  } else {
    elPromptStats.textContent = '未找到指令文件';
    elPromptContent.textContent = '（未找到 prompt.txt）';
  }
  if (d.user_prompt_exists && d.user_prompt_text) {
    elUserBox.classList.remove('missing');
    elUserBox.classList.toggle('collapsed', state.userPromptCollapsed);
    elUserHint.textContent = d.user_prompt_source === 'browser_direct'
      ? '🔒 浏览器原版直采（按下回车瞬间捕获，100% 未经 Gemini 经手）'
      : (d.user_prompt_source === 'cli_passed' ? '（派单时由 CLI 记录）' : '');
    elUserStats.textContent = fmtStats(d.user_prompt_text, d.user_prompt_bytes, d.user_prompt_truncated);
    elUserContent.textContent = d.user_prompt_text;
    elBtnToggleUser.textContent = state.userPromptCollapsed ? '展开' : '收起';
    elBtnToggleUser.hidden = false;
  } else {
    elUserBox.classList.add('missing', 'collapsed');
    elUserHint.textContent = '（该条为早期历史记录，未单独落盘用户原始口语；此后新派发的任务都会自动记录并展示在此处）';
    elUserStats.textContent = '历史记录无单独原话';
    elUserContent.textContent = '';
    elBtnToggleUser.hidden = true;
  }
  renderOutputTab();
}

function renderCancel() {
  const d = state.detail;
  const sameSelection = d && state.selectedKey === `${d.source}:${d.id}`;
  const retry = ['pending', 'failed'].includes(d?.status_detail?.cleanup_state);
  elCancel.hidden = !CANCEL_TOKEN || !sameSelection || !(
    (d.source === 'queue' && d.state === 'queued') ||
    (d.source === 'b' && (retry || ['starting', 'running'].includes(d.state)))
  );
  elCancel.textContent = retry ? '重试清理' : '取消任务';
  elCancel.disabled = state.cancelling.has(state.selectedKey);
}

elCancel.addEventListener('click', async () => {
  const d = state.detail;
  const key = state.selectedKey;
  if (elCancel.hidden || elCancel.disabled || !d || key !== `${d.source}:${d.id}`) return;
  const target = {source: d.source, id: d.id};
  if (!window.confirm(`${elCancel.textContent} ${target.source}:${target.id}？`)) return;
  state.cancelling.add(key);
  renderCancel();
  try {
    const res = await fetch('/api/cancel', {
      method: 'POST',
      headers: {'Content-Type': 'application/json', 'X-WCC-Cancel-Token': CANCEL_TOKEN},
      body: JSON.stringify(target),
    });
    const result = await res.json();
    if (!res.ok) throw new Error(result.error || `HTTP ${res.status}`);
    showToast(result.cleanup_status || result.state);
    await loadRuns(false);
  } catch (err) {
    showToast(`取消请求失败: ${err.message}`);
  } finally {
    state.cancelling.delete(key);
    renderCancel();
  }
});

async function loadDetail(source, id, keepTab = false) {
  const request = ++state.detailRequest;
  state.selectedKey = `${source}:${id}`;
  renderCancel();
  renderList();
  try {
    const res = await fetch(`/api/run?source=${encodeURIComponent(source)}&id=${encodeURIComponent(id)}`, { cache: 'no-store' });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const detail = await res.json();
    if (request !== state.detailRequest) return;
    state.detail = detail;
    if (!keepTab) {
      state.outputTab = state.detail.report_exists ? 'report' : (state.detail.stdout_text ? 'stdout' : 'report');
    }
    renderDetail();
  } catch (err) {
    if (request === state.detailRequest) showToast(`加载详情失败: ${err.message}`);
  }
}

async function loadRuns(autoSelectFirst = false, refreshDetail = true) {
  try {
    const res = await fetch(`/api/runs?limit=120&origin=${encodeURIComponent(PAGE_ORIGIN)}`, { cache: 'no-store' });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    state.runs = data.runs || [];
    renderList();
    if (autoSelectFirst && !state.selectedKey && state.runs.length > 0) {
      await loadDetail(state.runs[0].source, state.runs[0].id);
    } else if (refreshDetail && state.selectedKey) {
      const [src, ...rest] = state.selectedKey.split(':');
      await loadDetail(src, rest.join(':'), true);
    }
  } catch (err) {
    elList.innerHTML = `<div class="empty-state">加载失败: ${esc(err.message)}</div>`;
  }
}

elList.addEventListener('click', (e) => {
  const item = e.target.closest('.run-item');
  if (!item) return;
  const [src, ...rest] = item.dataset.key.split(':');
  loadDetail(src, rest.join(':'));
});

document.getElementById('source-pills').addEventListener('click', (e) => {
  const btn = e.target.closest('.pill');
  if (!btn) return;
  state.filterSource = btn.dataset.src;
  document.querySelectorAll('#source-pills .pill').forEach(p => p.classList.toggle('active', p === btn));
  renderList();
});

elSearch.addEventListener('input', () => {
  state.query = elSearch.value;
  renderList();
});

document.getElementById('chain-view').addEventListener('change', (event) => {
  state.groupChains = event.target.value === 'chain';
  renderList();
});

document.getElementById('output-tabs').addEventListener('click', (e) => {
  const btn = e.target.closest('.tab-btn');
  if (!btn) return;
  state.outputTab = btn.dataset.tab;
  renderOutputTab();
});

document.getElementById('btn-refresh').addEventListener('click', async () => {
  await loadRuns(false);
  showToast('已刷新本地最新记录');
});

document.getElementById('btn-layout').addEventListener('click', (e) => {
  state.stacked = !state.stacked;
  elSplit.classList.toggle('stacked', state.stacked);
  e.target.textContent = state.stacked ? '⬓ 上下对照' : '◫ 左右对照';
});

document.getElementById('btn-wrap').addEventListener('click', (e) => {
  state.wrap = !state.wrap;
  document.body.classList.toggle('no-wrap', !state.wrap);
  e.target.textContent = state.wrap ? '↩ 自动换行: 开' : '↩ 自动换行: 关';
});

document.getElementById('btn-expand-list').addEventListener('click', (e) => {
  state.expandList = !state.expandList;
  elList.classList.toggle('expanded-previews', state.expandList);
  e.target.classList.toggle('active', state.expandList);
  e.target.textContent = state.expandList ? '收起摘要' : '展开摘要';
});

elBtnToggleUser.addEventListener('click', () => {
  state.userPromptCollapsed = !state.userPromptCollapsed;
  elUserBox.classList.toggle('collapsed', state.userPromptCollapsed);
  elBtnToggleUser.textContent = state.userPromptCollapsed ? '展开' : '收起';
});

document.getElementById('btn-copy-user-prompt').addEventListener('click', () => {
  copyText(state.detail?.user_prompt_text || '', '原始提示词');
});

// Resizable left sidebar
(() => {
  const sidebarWidth = Array.from(document.styleSheets || []).flatMap(sheet => Array.from(sheet.cssRules))
    .find(rule => rule.selectorText === '.sidebar');
  const resizer = document.getElementById('sidebar-resizer');
  let dragging = false;
  resizer.addEventListener('mousedown', (e) => {
    dragging = true;
    resizer.classList.add('dragging');
    document.body.classList.add('resizing');
    e.preventDefault();
  });
  window.addEventListener('mousemove', (e) => {
    if (!dragging) return;
    const w = Math.max(260, Math.min(680, e.clientX));
    if (sidebarWidth) sidebarWidth.style.width = `${w}px`;
  });
  window.addEventListener('mouseup', () => {
    if (!dragging) return;
    dragging = false;
    resizer.classList.remove('dragging');
    document.body.classList.remove('resizing');
  });
})();

async function copyText(text, label) {
  if (!text) return showToast(`${label}为空`);
  try {
    await navigator.clipboard.writeText(text);
    showToast(`已复制${label}`);
  } catch {
    showToast('复制失败，请手动选中复制');
  }
}

document.getElementById('btn-copy-prompt').addEventListener('click', () => {
  copyText(state.detail?.prompt_text || '', '指令原文');
});

document.getElementById('btn-copy-output').addEventListener('click', () => {
  const d = state.detail;
  if (!d) return;
  const text = state.outputTab === 'report' ? d.report_text : (state.outputTab === 'stdout' ? d.stdout_text : d.stderr_text);
  copyText(text || '', '原始输出');
});

setInterval(() => {
  if (document.getElementById('chk-auto').checked && !document.hidden) {
    loadRuns(false);
  }
}, 5000);

const deepLink = new URLSearchParams(location.search);
const linkedSource = deepLink.get('source');
const linkedRun = deepLink.get('run');
if (linkedRun && ['a', 'b', 'queue'].includes(linkedSource)) {
  loadDetail(linkedSource, linkedRun);
  loadRuns(false, false);
} else {
  loadRuns(true);
}

(() => {
  const byId = id => document.getElementById(id);
  const drawer = byId('worktree-drawer');
  const confirmation = byId('worktree-confirm');
  const items = byId('worktree-items');
  const message = byId('worktree-message');
  const headers = {'X-WCC-Cancel-Token': CANCEL_TOKEN};
  let sequence = 0;
  let pending = null;

  async function query(path, options = {}) {
    const response = await fetch(path, {...options, headers: {...headers, ...options.headers}});
    const result = await response.json();
    if (!response.ok) throw new Error(result.error?.message || result.error || response.status);
    return result;
  }

  function element(tag, text, className) {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (className) node.className = className;
    return node;
  }

  function action(label, handler) {
    const button = element('button', label, 'btn');
    button.type = 'button';
    button.addEventListener('click', handler);
    return button;
  }

  function confirm(kind, row) {
    const frozen = Object.freeze({...row.snapshot, operation_id: crypto.randomUUID()});
    pending = {kind, frozen};
    byId('worktree-confirm-title').textContent = kind === 'merge' ? '确认快进合并' : '确认移除 checkout';
    byId('worktree-confirm-snapshot').textContent = Object.entries(frozen)
      .map(([key, value]) => key + ' = ' + value).join('\n');
    confirmation.showModal();
  }

  function card(row) {
    const node = element('article', undefined, 'worktree-card');
    const link = element('a', row.slug || row.worktree_id);
    link.href = '?wt=' + encodeURIComponent(row.worktree_id);
    node.append(link, element('p', row.branch_ref + ' · ' + row.status + ' · ' + row.verification),
      element('p', row.worktree_path));
    const actions = element('div', undefined, 'inline-controls wrap-controls');
    if (row.snapshot) {
      actions.append(action('查看差异', async () => {
        output.textContent = '读取差异…';
        try {
          const data = await query('/api/worktree-diff?id=' + encodeURIComponent(row.worktree_id));
          output.textContent = [data.diff, ...data.binary_files,
            data.truncated ? '输出已截断' : '', '未提交文件 ' + data.uncommitted_file_count].filter(Boolean).join('\n');
        } catch (error) {
          output.textContent = error.message;
        }
      }));
      if (row.status === 'active') actions.append(action('快进合并', () => confirm('merge', row)));
      if (['active', 'merged'].includes(row.status)) actions.append(action('移除', () => confirm('remove', row)));
    }
    const output = element('pre');
    node.append(actions, output);
    return node;
  }

  async function refresh(id = '') {
    const current = ++sequence;
    message.textContent = '读取工作区…';
    items.replaceChildren();
    try {
      const data = await query('/api/worktrees?view=full' + (id ? '&id=' + encodeURIComponent(id) : ''));
      if (sequence !== current) return;
      message.textContent = data.items.length ? '' : '没有工作区';
      items.append(...data.items.map(card));
    } catch (error) {
      if (sequence === current) message.textContent = error.message;
    }
  }

  async function observeOperation(id) {
    for (let attempt = 0; attempt < 60; attempt++) {
      const data = await query('/api/worktree-ops?operation_id=' + encodeURIComponent(id));
      if (['succeeded', 'failed', 'needs_recovery'].includes(data.phase)) return data;
      await new Promise(resolve => setTimeout(resolve, 500));
    }
    return {phase: '操作仍在进行'};
  }

  byId('worktree-confirm-submit').addEventListener('click', async () => {
    if (!pending) return;
    const {kind, frozen} = pending;
    confirmation.close();
    pending = null;
    try {
      await query('/api/worktree-' + kind, {
        method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(frozen),
      });
      message.textContent = '操作已登记';
      const result = await observeOperation(frozen.operation_id);
      await refresh();
      message.textContent = result.result?.error?.message || result.phase;
    } catch (error) {
      message.textContent = error.message;
    }
  });
  byId('worktree-confirm-close').addEventListener('click', () => confirmation.close());
  byId('worktree-close').addEventListener('click', () => drawer.close());
  byId('worktree-refresh').addEventListener('click', () => refresh());
  byId('btn-worktrees').addEventListener('click', () => {
    drawer.showModal();
    refresh();
  });
  if (CANCEL_TOKEN && deepLink.get('wt')) {
    drawer.showModal();
    refresh(deepLink.get('wt'));
  }
})();
