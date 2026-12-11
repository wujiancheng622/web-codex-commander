# Gemini 网页端指挥本地 Codex 机制与程序化质量门禁：完整设计与实现文档（v1.0.9 / CLI v3.1 / Gate v2）

> **文档定位**：本文件完整记录「Gemini 网页端指挥本地 Codex 扩展与底座」及「程序化质量门禁（`gate_eval.py` v2）」的架构设计、现有规则清单、防无脑否决且不漏严重问题的闭环机制、以及关键代码实现。同步作为 Antigravity 桌面端与后续网页端自动化量化流水线的共用参考底座。

---

## 一、总体架构与文件清单

### 1.1 四层解耦架构

```text
[用户 @ Gemini 网页端 / Antigravity 桌面端]
   │
   ▼
Layer 1 · 前端控制面板
   ├── 网页端：Chrome MV3 扩展 v1.0.9 (chrome-extension/content.js + manifest.json)
   │     默认启用「模式 B（联动主输入框）」与「启用程序化门禁审稿（gate=strict）」；
   │     派给 Codex 时强制注入 @Desktop Commander Remote Mcp @DevSpace + 顶部路由胶囊；
   │     普通 Gemini 聊天可选自动附带本地 MCP，绝不带 Codex 胶囊。
   └── 桌面端：Antigravity 侧边栏 MCP App (C:\Users\Administrator\.gemini\config\plugins\codex-commander\)
         同款默认勾选「启用程序化门禁审稿」，自动注入 gate=strict。
   │
   ▼
Layer 2 · 编排与双向翻译大脑 (web-codex-commander / antigravity-codex-commander Skill)
   - 默认走 Gemini，仅顶部带路由胶囊或显式点名才调 Codex（正文分阶段模型/档位覆盖优先于面板默认值）；
   - 向下翻译：先本地摸底 -> 写零歧义 UTF-8 施工单 + 安全红线 + 反和稀泥条款；
   - 向上翻译：剥离 Codex 防御性免责套话，输出人话决策简报；
   - gate=strict 模式下：剥夺 Codex 主观 APPROVE/RETURN 否决权，改为结构化扫描仪 + 内部闭环仲裁。
   │
   ▼
Layer 3 · 本地统一静默执行桥接 (commander_cli.py v3.1)
   ├── Channel A：直调既有 quant-manual-mcp 的 ManualService（6 工具，共用 SQLite 台账与 WSL bwrap 沙盒）
   └── Channel B：Win/WSL2 异步 detached 执行
         - 通过 pythonw.exe + CREATE_NO_WINDOW + SW_HIDE 彻底零黑框后台静默运行；
         - Windows 直启原生 codex.exe（绕开 codex.cmd 展开 %VAR%），WSL2 走 wsl.exe + /usr/bin/timeout -k 10s；
         - Pre-spawn 预写 starting 防竞态、Win32 PID+creation_time 身份校验（含 child_pid 子进程树清理）、
           严格只读 exec-check、强制 turn.completed 终态校验、统一 JSON 错误封装。
   │
   ▼
Layer 4 · 确定性程序化质量门禁 (gate_eval.py v2 + waivers.json)
   - 作为最终通过与否的唯一确定性裁判，取代 Codex 主观否决。
```

### 1.2 核心本地文件路径清单

- **设计文档（本文件）**：`D:\CodexTasks\web-codex-commander\DESIGN_AND_IMPLEMENTATION.md`
- **程序化门禁引擎（v2）**：`D:\CodexTasks\web-codex-commander\gate_eval.py`
- **显式豁免配置**：`D:\CodexTasks\web-codex-commander\waivers.json`
- **本地执行桥接（v3.1）**：`D:\CodexTasks\web-codex-commander\commander_cli.py`
- **Chrome 扩展源码（v1.0.9）**：
  - `D:\CodexTasks\web-codex-commander\chrome-extension\manifest.json`
  - `D:\CodexTasks\web-codex-commander\chrome-extension\content.js`
  - `D:\CodexTasks\web-codex-commander\chrome-extension\styles.css`
- **技能与桌面端同步文件**：
  - `D:\CodexTasks\web-codex-commander\skill_draft_v2.md`（网页端技能参考镜像，云端最新版已补充 `gate=strict` 与分阶段模型覆盖）
  - `C:\Users\Administrator\.agents\skills\antigravity-codex-commander\SKILL.md`（桌面端同步版技能，含 3.4 程序化门禁）
  - `C:\Users\Administrator\.gemini\config\plugins\codex-commander\server.py` 与 `ui-src\app.ts`（桌面端同步版面板）
- **试点扫描实证留痕**：
  - `D:\CodexTasks\web-codex-commander\runs\20261208_112345_2e22469e_gate_pilot_scan\codex_report.md`

---

## 二、如何既避免 Codex 无脑否决，又不漏放真正严重的问题？

### 2.1 核心矛盾
在多轮实战中发现，高阶 Codex（尤其是 `xhigh` / `max`）一旦拥有 `APPROVE / RETURN` 一票否决权，出于防御性偏置，即使核心逻辑 99% 正常，也会通过构造 50ms 极端竞态、人工篡改状态文件或纯理论担忧反复输出 `RETURN`，导致无限返修。但如果为了避免无限返修而做成“纯静态白名单（没写进规则库的问题一律丢弃）”，又会产生**漏放规则库未覆盖的全新严重漏洞**的风险。

### 2.2 解决方案：三层漏斗 + 内部闭环仲裁（不踢皮球给用户）

1. **第一层：剥夺 Codex 否决权，强制结构化打标**
   - `gate=strict` 下禁止 Codex 输出 `APPROVE`/`RETURN`，只要求输出严格 JSON（`findings.json`）：
     `{id, severity(P0|P1|P2), rule_id, file_and_line, real_trigger, repro_cmd, uses_mock_or_tamper, summary}`。
2. **第二层：确定性门禁脚本 `gate_eval.py` 四态分流**
   - **内置硬不变量检查**：先对目标目录跑确定性检查（不依赖模型主观判断）；
   - **输入防空扫校验**：`--target` 必须为有效目录、`--findings-json` 必须存在且符合 Schema，非法输入一律返回 `INPUT_ERROR`（退出码 `3`），杜绝空扫误判 `PASS`；
   - **四档自动过滤与分流**：
     - 命中 `waivers.json`（同时匹配 `rule_id` 与 `scope` 路径）→ `WAIVED`（放行）；
     - `severity == P2`（风格、注释、理论免责、可选优化）→ `INFO_BACKLOG`（归档不阻塞）；
     - `uses_mock_or_tamper == true` 或缺少真实触发场景 `real_trigger` → `FILTERED_NOISE`（过滤不阻塞）；
     - 非 mock 且有真实触发场景的 `P0 / P1`：
       - 命中已知硬规则库（`KNOWN_HARD_RULES`）→ **`FAIL_FIX_REQUIRED`**（退出码 `1`，内部自动修复最多 2 轮并重跑门禁）；
       - 属于规则库尚未覆盖的新问题（含因只读边界未提供 `repro_cmd` 的真问题）→ **`ESCALATE_INTERNAL_ARBITRATION`**（退出码 `2`）。
3. **第三层：未覆盖严重问题的内部单轮仲裁与规则生长**
   - 触发 `ESCALATE_INTERNAL_ARBITRATION` 时，**不把技术排查皮球踢回给用户**，而是内部发起 1 轮聚焦“真实报错/精确代码行”的二审仲裁：
     - 确认为真实业务/工程缺陷 → 内部修复并把该检查沉淀为新的永久回归单测/规则；
     - 确认为极端合成或非核心边缘 → 记入 `waivers.json` 或 `backlog` 放行。
   - **唯一暂停请用户拍板的情况**：仅限改变核心策略口径/业务目标，或涉及模拟/实盘（`8001/8003`）与资金授权。

---

## 三、当前 `gate_eval.py` v2 已实现的规则清单与已知覆盖边界

### 3.1 当前内置实跑的 6 条确定性不变量

| 规则 ID | 检查内容 | 实现方式（v2 加固后） |
| :--- | :--- | :--- |
| `INV-PY-SYNTAX` | 目标目录 Python 语法完整性 | 纯内存 `compile(src, path, 'exec')`，零磁盘写入（不触发 `__pycache__` 创建） |
| `INV-JS-SYNTAX` | Chrome 扩展 JS 语法完整性 | `node --check` 静态校验 |
| `INV-MANIFEST-JSON` | Chrome 扩展清单合法性 | 校验 JSON 解析、`manifest_version === 3`、`name`、`version` |
| `INV-CLI-ERRORS-JSON` | CLI 异常必须输出结构化 JSON | 实跑缺必填参数（`invalid_arguments`, rc=2）与越界目录（`unmanaged_run_dir`, rc=2） |
| `INV-NO-TRADE-PORTS` | 禁止硬编码模拟/实盘交易端点 | 正则扫描 `commander_cli.py` 确保无 `localhost/127.0.0.1:8001/8003` |
| `INV-QUILL-NORM` | Gemini 富文本编辑器关键防护 | 校验 `content.js` 保留 Quill 段落双换行折叠与前导空行剥离逻辑 |

### 3.2 当前已登记的硬规则 ID 集合（`KNOWN_HARD_RULES`）
除上述 6 条本地自动实跑规则外，还预登记了 4 条供扫描器命中的硬阻塞分类：`SECURITY-TRADE-PORT`、`SECURITY-LEDGER-WRITE`、`DATA-LOOKAHEAD`、`CONTRACT-SIGNATURE`。

### 3.3 当前豁免表（`waivers.json`，按 `rule_id + scope` 精确匹配）
1. `BYPASS_SANDBOX_WIN_REQUIRED`（`scope: commander_cli.py`）：Windows `codex exec` 使用 `--sandbox read-only` 会触发 `orchestrator_helper_exit_nonzero` 导致无法启动 PowerShell，因此直连通道保留 `--dangerously-bypass-approvals-and-sandbox`，由施工单红线与 Channel A 的 WSL bwrap 沙盒兜底。
2. `WSL_SECONDARY_PROBE`（`scope: commander_cli.py`）：WSL 取消时不在 Windows 侧二次拉起新 `wsl.exe` 查 `/proc`（防 WSL 休眠/卡死时取消命令挂起），依靠 Linux 侧 `timeout -k 10s` + Windows 侧 `taskkill /F /T` 退出码校验。

### 3.4 已知待扩展的 5 条高杠杆通用/量化规则（供后续推广到量化流水线）
1. 执行权限与隔离边界（动态检查默认禁网、禁访问交易/生产状态、限制写入目录）；
2. 检查完整性与输入哈希绑定（记录目标版本、文件哈希与实际覆盖数，防部分跳过）；
3. 对外契约与状态一致性（接口返回、退出码、并发原子提交与中断恢复）；
4. 决策时点可见性（量化防未来函数、延迟披露与交易日历对齐）；
5. 数值守恒与独立对账（成交、费用、现金、持仓与净值独立复算）。

---

## 四、Chrome 扩展（v1.0.9）关键可用性设计

- **富文本编辑器兼容（v1.0.7 核心修复）**：Gemini 网页版 Quill 编辑器会把 `\n` 渲染为 `<p>` 段落，导致 `innerText` 读出 `\n\n`；`normText()` 已折叠连续空行，确保写入校验在真实页面稳定通过。
- **路由防污染**：`stripLeadingHeaders()` 先剥离前导空行再剥离独立成行的 MCP/路由头，保留正文引用；模式 B 发送确认后才取消激活，失败/取消/切对话自动回滚原稿；`savePrefs/loadPrefs` 加 `chrome.runtime?.id` + `try/catch` 消除热刷新红标。
- **默认极简体验**：默认隐藏模式 A（可一键展开），默认勾选「普通 Gemini 聊天附带本地 MCP」与「启用程序化门禁审稿（Gate 试点）」。
