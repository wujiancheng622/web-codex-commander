import {
  App,
  applyDocumentTheme,
  applyHostStyleVariables,
  type McpUiHostContext,
} from '@modelcontextprotocol/ext-apps';

interface ModelInfo {
  slug: string;
  visibility: string;
  default_effort: string;
  efforts: string[];
}

interface ChannelInfo {
  id: string;
  label: string;
  desc: string;
}

interface Prefs {
  model: string;
  reasoning_effort: string;
  channel: string;
  deadline: number;
  show_hidden_models: boolean;
  show_panel_send: boolean;
  strict_gate: boolean;
}

const DEADLINE_OPTIONS: Array<{ sec: number; label: string }> = [
  { sec: 900, label: '15分钟' },
  { sec: 1800, label: '30分钟' },
  { sec: 3600, label: '60分钟' },
];

interface CommanderState {
  models: ModelInfo[];
  efforts: string[];
  channels: ChannelInfo[];
  prefs: Prefs;
}

const QUICK_MODELS = ['gpt-6.2-sol', 'gpt-6.2-astra', 'gpt-6.1-terra', 'gpt-6-luna'];

const state: {
  data: CommanderState;
  mountedToMainInput: boolean;
  canMessage: boolean;
  canContext: boolean;
  canServer: boolean;
  busy: boolean;
  statusMsg: string;
  statusKind: 'info' | 'ok' | 'err';
} = {
  data: {
    models: [
      { slug: 'gpt-6.2-sol', visibility: 'list', default_effort: 'high', efforts: ['low', 'medium', 'high', 'xhigh', 'max', 'ultra'] },
      { slug: 'gpt-6.2-astra', visibility: 'list', default_effort: 'high', efforts: ['low', 'medium', 'high', 'xhigh', 'max', 'ultra'] },
      { slug: 'gpt-6.1-terra', visibility: 'list', default_effort: 'high', efforts: ['low', 'medium', 'high', 'xhigh', 'max', 'ultra'] },
      { slug: 'gpt-6-luna', visibility: 'list', default_effort: 'medium', efforts: ['low', 'medium', 'high', 'xhigh', 'max'] },
    ],
    efforts: ['low', 'medium', 'high', 'xhigh', 'max', 'ultra'],
    channels: [
      { id: 'auto', label: '自动路由', desc: '按任务所在环境自动选 MCP / Win / WSL' },
      { id: 'mcp', label: '研报沙盒 MCP', desc: '走 quant-manual-research 隔离查库与沙盒' },
      { id: 'windows_cli', label: 'Windows CLI', desc: 'Windows codex 最高权限（QMT/网关/D盘）' },
      { id: 'wsl_cli', label: 'WSL2 CLI', desc: 'WSL codex 最高权限（Ubuntu/ETF/Linux）' },
    ],
    prefs: {
      model: 'gpt-6.2-sol',
      reasoning_effort: 'high',
      channel: 'auto',
      deadline: 3600,
      show_hidden_models: false,
      show_panel_send: false,
      strict_gate: true,
    },
  },
  mountedToMainInput: false,
  canMessage: false,
  canContext: false,
  canServer: false,
  busy: false,
  statusMsg: '',
  statusKind: 'info',
};

const app = new App({ name: 'Codex 指挥台', version: '1.0.0' }, {});

function applyHostCtx(ctx?: McpUiHostContext) {
  if (!ctx) return;
  if (ctx.theme) applyDocumentTheme(ctx.theme);
  if (ctx.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
}

function selectedModelObj(): ModelInfo {
  const found = state.data.models.find((m) => m.slug === state.data.prefs.model);
  return found || state.data.models[0];
}

function clampEffortToModel() {
  const m = selectedModelObj();
  if (!m.efforts.includes(state.data.prefs.reasoning_effort)) {
    state.data.prefs.reasoning_effort = m.efforts.includes('max') ? 'max' : m.efforts[m.efforts.length - 1] || 'high';
  }
}

function buildDirectiveText(): string {
  const { model, reasoning_effort, channel, deadline, strict_gate } = state.data.prefs;
  const effDeadline = typeof deadline === 'number' && deadline > 0 ? deadline : 3600;
  const gatePart = strict_gate ? ' gate=strict' : '';
  const lines = [
    `[CODEX_ROUTE_DIRECTIVE route=codex model=${model} effort=${reasoning_effort} channel=${channel} deadline=${effDeadline}${gatePart} permissions=full_autonomous]`,
    `用户通过「Codex 指挥台」指定下一条消息必须交给 Codex 执行：`,
    `- 模型：${model}`,
    `- 推理强度：${reasoning_effort}`,
    `- 通道偏好：${channel}`,
    `- 超时上限：${Math.round(effDeadline / 60)} 分钟（${effDeadline} 秒）`,
    `- 权限：若走直连 Codex CLI（Windows 或 WSL），必须使用 --dangerously-bypass-approvals-and-sandbox；若走研报沙盒 MCP，透传 model 与 reasoning_effort。`,
  ];
  if (strict_gate) {
    lines.push(`- 门禁模式：gate=strict（启用程序化质量门禁审稿：Codex 仅输出结构化 JSON P0/P1/P2，由本地 gate_eval.py 与项目单测裁决，内部闭环不踢皮球）。`);
  }
  lines.push(`- 强制要求：先将用户口语翻译成零歧义施工单再派给 Codex；拿到结果后剥离防御性免责废话，用人话重点汇报。`);
  return lines.join('\n');
}

function setStatus(msg: string, kind: 'info' | 'ok' | 'err' = 'info') {
  state.statusMsg = msg;
  state.statusKind = kind;
  render();
}

async function persistPrefs(includePanelToggle = false) {
  if (!state.canServer) return;
  const args: Record<string, unknown> = {
    model: state.data.prefs.model,
    reasoning_effort: state.data.prefs.reasoning_effort,
    channel: state.data.prefs.channel,
    deadline: state.data.prefs.deadline || 3600,
    show_hidden_models: state.data.prefs.show_hidden_models,
    strict_gate: state.data.prefs.strict_gate,
  };
  if (includePanelToggle) {
    args.show_panel_send = state.data.prefs.show_panel_send;
  }
  try {
    await app.callServerTool({
      name: 'save_commander_prefs',
      arguments: args,
    });
  } catch {
    delete args.strict_gate;
    if (includePanelToggle) {
      delete args.show_panel_send;
    }
    try {
      await app.callServerTool({ name: 'save_commander_prefs', arguments: args });
    } catch {
      // Non-fatal
    }
  }
}

async function syncCapsuleIfMounted() {
  if (!state.mountedToMainInput || !state.canContext) return;
  await app.updateModelContext({
    content: [{ type: 'text', text: buildDirectiveText() }],
  });
}

async function onPreferenceChanged(includePanelToggle = false) {
  clampEffortToModel();
  render();
  await persistPrefs(includePanelToggle);
  if (state.mountedToMainInput) {
    try {
      await syncCapsuleIfMounted();
      setStatus(`已同步胶囊配置：${state.data.prefs.model} · ${state.data.prefs.reasoning_effort}`, 'ok');
    } catch (err) {
      setStatus(`同步胶囊失败：${String(err)}`, 'err');
    }
  }
}

async function toggleMainInputMount() {
  if (!state.canContext || state.busy) return;
  state.busy = true;
  render();
  try {
    if (!state.mountedToMainInput) {
      await app.updateModelContext({
        content: [{ type: 'text', text: buildDirectiveText() }],
      });
      state.mountedToMainInput = true;
      setStatus(`已挂载到原主输入框：下条消息将走 Codex (${state.data.prefs.model} · ${state.data.prefs.reasoning_effort})`, 'ok');
    } else {
      await app.updateModelContext({ content: [] });
      state.mountedToMainInput = false;
      setStatus('已清除胶囊：原主输入框恢复纯 Gemini 模式', 'info');
    }
  } catch (err) {
    setStatus(`更新主输入框状态失败：${String(err)}`, 'err');
  } finally {
    state.busy = false;
    render();
  }
}

function visibleModels(): ModelInfo[] {
  if (state.data.prefs.show_hidden_models) return state.data.models;
  const listed = state.data.models.filter((m) => m.visibility !== 'hide' || m.slug === state.data.prefs.model);
  return listed.length ? listed : state.data.models;
}

function escapeHtml(value: string): string {
  return value
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function render() {
  const root = document.getElementById('app');
  if (!root) return;

  const models = visibleModels();
  const currentModel = selectedModelObj();
  const { model, reasoning_effort, channel, deadline, show_hidden_models, strict_gate } = state.data.prefs;
  const effDeadline = typeof deadline === 'number' && deadline > 0 ? deadline : 3600;
  const noConversation = !state.canMessage && !state.canContext;

  root.innerHTML = `
    <div class="shell">
      <header class="hdr">
        <div class="title-row">
          <span class="title">Codex 指挥台</span>
          <span class="badge ${noConversation ? 'badge-warn' : 'badge-ok'}">
            ${noConversation ? '全局预览（无关联对话）' : '已绑定当前对话'}
          </span>
        </div>
        <div class="route-banner ${state.mountedToMainInput ? 'route-codex' : 'route-gemini'}">
          ${
            state.mountedToMainInput
              ? `<span>⚡ 原输入框已挂载 Codex：<b>${escapeHtml(model)}</b> · <b>${escapeHtml(reasoning_effort)}</b> · ${escapeHtml(channel)}${strict_gate ? ' · 程序化门禁' : ''}</span>`
              : `<span>🟢 原主输入框默认：<b>纯 Gemini</b>（不点下方挂载开关就不会叫 Codex）</span>`
          }
        </div>
      </header>

      ${
        noConversation
          ? `<div class="notice">当前在左侧全局视图打开。你仍可调整并保存默认模型偏好；如需联动具体对话，请从聊天右上角 <b>+</b> 菜单打开「Codex 指挥台」。</div>`
          : ''
      }

      <section class="card">
        <div class="sec-head">
          <span class="sec-title">1. 模型与推理参数</span>
          <label class="chk">
            <input id="chk-hidden" type="checkbox" ${show_hidden_models ? 'checked' : ''} />
            <span>显示隐藏模型</span>
          </label>
        </div>

        <div class="field">
          <label class="lbl" for="sel-model">Codex 模型</label>
          <select id="sel-model" class="select">
            ${models
              .map(
                (m) =>
                  `<option value="${escapeHtml(m.slug)}" ${m.slug === model ? 'selected' : ''}>${escapeHtml(m.slug)}${
                    m.visibility === 'hide' ? ' (hidden)' : ''
                  }</option>`
              )
              .join('')}
          </select>
          <div class="pills quick-models">
            ${QUICK_MODELS.filter((slug) => models.some((m) => m.slug === slug))
              .map(
                (slug) =>
                  `<button type="button" class="pill ${slug === model ? 'active' : ''}" data-model="${escapeHtml(slug)}">${escapeHtml(
                    slug
                  )}</button>`
              )
              .join('')}
          </div>
        </div>

        <div class="field">
          <div class="lbl">推理强度（Effort）</div>
          <div class="pills">
            ${state.data.efforts
              .map((eff) => {
                const supported = currentModel.efforts.includes(eff);
                return `<button type="button" class="pill ${eff === reasoning_effort ? 'active' : ''}" data-effort="${eff}" ${
                  supported ? '' : 'disabled title="当前模型不支持该推理档位"'
                }>${eff}</button>`;
              })
              .join('')}
          </div>
        </div>

        <div class="field">
          <div class="lbl">执行通道</div>
          <div class="pills">
            ${state.data.channels
              .map(
                (ch) =>
                  `<button type="button" class="pill ${ch.id === channel ? 'active' : ''}" data-channel="${escapeHtml(
                    ch.id
                  )}" title="${escapeHtml(ch.desc)}">${escapeHtml(ch.label)}</button>`
              )
              .join('')}
          </div>
        </div>

        <div class="field">
          <div class="lbl">超时上限</div>
          <div class="pills">
            ${DEADLINE_OPTIONS.map(
              (opt) =>
                `<button type="button" class="pill ${opt.sec === effDeadline ? 'active' : ''}" data-deadline="${opt.sec}">${opt.label}</button>`
            ).join('')}
          </div>
        </div>

        <label class="chk" title="审稿试点：让 Codex 只输出结构化 P0/P1/P2 与真实复现，由本地 gate_eval.py 确定性判定通过，内部闭环不踢皮球">
          <input id="chk-strict-gate" type="checkbox" ${strict_gate ? 'checked' : ''} />
          <span>启用程序化门禁审稿（Gate 试点）</span>
        </label>
      </section>

      <section class="card">
        <div class="sec-head">
          <span class="sec-title">2. 原主输入框路由开关</span>
        </div>
        <p class="hint">点一次挂载后，你在 Antigravity 原输入框打字回车就会带路由胶囊走 Codex；不点就直接走 Gemini。</p>
        <div class="btn-row">
          <button type="button" id="btn-mount" class="btn ${state.mountedToMainInput ? 'btn-active' : 'btn-primary'}" ${
            !state.canContext || state.busy ? 'disabled' : ''
          }>
            ${state.mountedToMainInput ? '✓ 已挂载 Codex（点此切回纯 Gemini）' : `⚡ 为下一条消息挂载 Codex（${escapeHtml(model)} · ${escapeHtml(reasoning_effort)}）`}
          </button>
        </div>
      </section>

      ${
        state.statusMsg
          ? `<div class="toast toast-${state.statusKind}">${escapeHtml(state.statusMsg)}</div>`
          : ''
      }

      <section class="card">
        <div class="sec-head">
          <span class="sec-title">透明审计 · 指令与原始输出</span>
        </div>
        <p class="hint">对照查看 Gemini 实际下发的 prompt.txt 与 Codex 返回的原始输出（在浏览器中打开本地 127.0.0.1:18765）。</p>
        <div class="btn-row">
          <button type="button" id="btn-open-audit" class="btn btn-ghost" style="width:100%;">🔍 查看下发指令与原始输出</button>
        </div>
      </section>
    </div>
  `;

  document.getElementById('chk-hidden')?.addEventListener('change', (ev) => {
    state.data.prefs.show_hidden_models = (ev.target as HTMLInputElement).checked;
    void onPreferenceChanged();
  });

  document.getElementById('chk-strict-gate')?.addEventListener('change', (ev) => {
    state.data.prefs.strict_gate = (ev.target as HTMLInputElement).checked;
    void onPreferenceChanged();
  });

  document.getElementById('sel-model')?.addEventListener('change', (ev) => {
    state.data.prefs.model = (ev.target as HTMLSelectElement).value;
    void onPreferenceChanged();
  });

  root.querySelectorAll<HTMLButtonElement>('[data-model]').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.data.prefs.model = btn.dataset.model || state.data.prefs.model;
      void onPreferenceChanged();
    });
  });

  root.querySelectorAll<HTMLButtonElement>('[data-effort]').forEach((btn) => {
    btn.addEventListener('click', () => {
      if (btn.disabled) return;
      state.data.prefs.reasoning_effort = btn.dataset.effort || state.data.prefs.reasoning_effort;
      void onPreferenceChanged();
    });
  });

  root.querySelectorAll<HTMLButtonElement>('[data-deadline]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const val = Number(btn.dataset.deadline);
      if (val > 0) {
        state.data.prefs.deadline = val;
        void onPreferenceChanged();
      }
    });
  });

  root.querySelectorAll<HTMLButtonElement>('[data-channel]').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.data.prefs.channel = btn.dataset.channel || state.data.prefs.channel;
      void onPreferenceChanged();
    });
  });

  document.getElementById('btn-mount')?.addEventListener('click', () => {
    void toggleMainInputMount();
  });

  document.getElementById('btn-open-audit')?.addEventListener('click', () => {
    void openAuditViewer();
  });
}

async function openAuditViewer() {
  const url = 'http://127.0.0.1:18765/desktop';
  try {
    const res = await app.callServerTool({ name: 'open_audit_viewer', arguments: {} });
    if (!res?.isError) {
      setStatus('已在系统浏览器打开桌面端专属审计页（127.0.0.1:18765/desktop）', 'ok');
      return;
    }
  } catch {
    // Fall back to host openLink if MCP server process hasn't reloaded yet
  }
  try {
    await app.openLink({ url });
    setStatus('已请求打开桌面端专属审计页（127.0.0.1:18765/desktop）', 'ok');
  } catch {
    setStatus('请手动在浏览器打开 http://127.0.0.1:18765/desktop（或重启 Antigravity 使按钮生效）', 'info');
  }
}

function ingestStatePayload(payload: unknown) {
  if (!payload || typeof payload !== 'object') return;
  const obj = payload as Partial<CommanderState>;
  if (Array.isArray(obj.models) && obj.models.length > 0) state.data.models = obj.models;
  if (Array.isArray(obj.efforts) && obj.efforts.length > 0) state.data.efforts = obj.efforts;
  if (Array.isArray(obj.channels) && obj.channels.length > 0) state.data.channels = obj.channels;
  if (obj.prefs && typeof obj.prefs === 'object') {
    state.data.prefs = { ...state.data.prefs, ...obj.prefs };
  }
  clampEffortToModel();
  render();
}

// Register handlers BEFORE connect() so initial tool input/result are never missed.
app.ontoolinput = () => {
  render();
};

app.ontoolresult = (result) => {
  if (result?.structuredContent) {
    ingestStatePayload(result.structuredContent);
  }
};

app.onhostcontextchanged = (ctx) => {
  applyHostCtx(ctx);
};

async function boot() {
  render();
  await app.connect();
  applyHostCtx(app.getHostContext());

  const caps = app.getHostCapabilities();
  state.canMessage = Boolean(caps?.message);
  state.canContext = Boolean(caps?.updateModelContext);
  state.canServer = Boolean(caps?.serverTools);
  render();

  if (state.canServer) {
    try {
      const fresh = await app.callServerTool({ name: 'get_commander_state', arguments: {} });
      if (fresh?.structuredContent) {
        ingestStatePayload(fresh.structuredContent);
      }
    } catch {
      // Initial tool result or fallback defaults are already rendered.
    }
  }
}

void boot();
