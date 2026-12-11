# Web Codex Commander 轻量化增强设计方案（Win/WSL 双通道 + 本地 Skill 复用 · V2 修订稿）

> **编制日期**：2026-12-10  
> **版本演进**：V1（SHA-256 `6F43D27CECE21272D03AEBA07C968E2413CFA33C0969AB160DEB2C87A9E34977`）经本地 Codex `gpt-6.2-sol / high` 第一轮评审（`20261211_083109_54998cbb_commander_v45_review_r1`）与网页端 Gemini 交叉收敛，并纳入用户补充要求（**同时适配 Windows + WSL2 双通道 Codex CLI，且所有核心能力沉淀在 CLI/API 层供本地 Skill 与网页端共同复用**），形成本 V2 修订稿。  
> **目标仓库**：`D:\CodexTasks\web-codex-commander`  
> **施工模型计划**：两轮评审使用 `gpt-6.2-sol / high`，定稿后交由 `gpt-6.2-sol / medium` 施工并全量回归验收。

---

## 一、核心架构原则：Win/WSL 双通道对称 + 本地 Skill 复用

1. **能力下沉 CLI/API，网页端与本地 Skill 一套底座共用**：
   - `--queue-on-lock`、`exec-queue-list`、`exec-queue-cancel`、`--chain-id`、`exec-check` 静默观测指标与 `/api/web-status` 全部原生沉淀在 `commander_cli.py` 与 `runs_viewer.py` 中，通过 `--caller-scope` 区分调用方（网页端 `local_cli` / 本地 Skill / `pipeline:<key>`），**本地 Skill（如 Antigravity / 本地 CLI 脚本）与网页端扩展插件直接复用同一套能力与 SQLite 账本**，绝不把核心调度逻辑写死在浏览器 JS 里。
   - 施工完成后同步更新本地 Skill 说明文档（保持 `commander_cli.py` 新参数与本地/网页 Skill 文档一致）。
2. **Windows + WSL2 双通道完全对称**：
   - 统一规范化 `workspace_key(cwd, channel)`：将 Windows 路径（如 `D:\src\repo`）与对应的 WSL 挂载路径（`/mnt/d/src/repo`）映射到**同一个规范化锁键**（WSL 原生路径如 `/home/wjc/...` 规范化为 `wsl:/home/wjc/...`），确保 Windows Codex 与 WSL Codex 操作同一仓库时共享互斥锁与排队队列，互不踩踏。
   - 排队接力、静默观测、一键取消与清理核验（`cleanup_state`）对 `channel=win` 与 `channel=wsl` 完全一致支持；插件通知与审计面板清晰展示 `channel`（`win` / `wsl`）。

---

## 二、R1 评审全部 11 项问题闭环记录

| R1 项 | 问题摘要 | V2 精确闭环方案 |
| :--- | :--- | :--- |
| **P0-1** | `UNIQUE(request_id)` 与现有 `(caller_scope, request_id)` 冲突；排队与直接启动幂等分裂 | `--queue-on-lock` 要求显式 `--request-id`（默认直接启动仍允许空 ID）；按 `(caller_scope, request_id)` 跨 `queued_launches` 与 `request_receipts` 统一判重并冻结已解析参数与 prompt 正文；在同一 `BEGIN IMMEDIATE` 事务中完成认领队列项、登记 `runs` 与 `request_receipts`、接管 `workspace_locks` 并回填 `launched_run_id` |
| **P0-2** | 非队首抢跑、漏掉后续插队 B 失败、死进程仍显示 `running`、取消与认领无原子边界 | 同 `workspace_key` 仅允许 FIFO 队首认领；认领事务中重验实际前序与同锁最近终态 run（任一前序非 `succeeded` 或清理未确认即中止记 `aborted_dependency_failed`）；检测到锁持有进程已死但状态未对账时拒绝抢锁并标记待核对；取消与认领共用条件原子更新 `WHERE queue_id=? AND status='queued'`，取消胜出则 waiter 自行退出，不再按 PID 强杀 waiter |
| **P0-3** | `/web` 反射 CORS 泄露 CSRF token；无防嵌入头；`localhost:18765` 与 `127.0.0.1:18765` 不一致 | 拆分 CORS 策略：`/api/capture` 保留原 CORS；`/web` 令牌页与 `POST /api/cancel` **禁止返回任何 `Access-Control-Allow-Origin`**，`/web` 加 `Content-Security-Policy: frame-ancestors 'none'`；仅规范 `Host == 127.0.0.1:18765` 才注入内存随机 `CANCEL_CSRF_TOKEN`（`localhost:18765` 302 跳转至 `http://127.0.0.1:18765`）；`POST /api/cancel` 严格校验规范 `Host`、精确 `Origin == http://127.0.0.1:18765`、限长 JSON 对象与常量时间 token |
| **P0-4** | CLI 前缀模糊匹配误杀；前端详情乱序返回覆盖；Channel A 越界取消；终态重清缺失 | 前端 `loadDetail()` 引入递增序号丢弃过期响应，确认框与 POST 共用精确完整 `(source, id)`；服务端精确匹配（跳过 CLI 前缀模糊匹配）；首版仅开放 `source=b`（覆盖 `win` 与 `wsl`）与 `source=queue`，Channel A 保持只读；凡 `cleanup_state in ('pending', 'failed')`（含已终态）均展示幂等重清按钮 |
| **P1-1** | 25 条截断漏通知/少计角标；缺通知图标；SW 并发与去重语义不清 | 新增轻量 `GET /api/web-status?since_ts=<cursor>&origin=web` 返回全量活跃计数 `{running, starting, queued}` + 服务端时间戳 + 游标后新终态列表；扩展打包轻量 `icon.png` 供 `notifications.create` 使用；SW 顶层注册监听、固定 60s `chrome.alarms`、串行轮询、持久化有界游标至 `chrome.storage.local` 并用稳定通知 ID `wcc-done-<run_id>` |
| **P1-2** | `/web?run=...` 深链无效；回填覆盖草稿；终态 `elapsed_sec` 为空 | `/web` 前端读取 `location.search` 的 `source` 与 `run` 直调 `/api/run` 加载目标；终态耗时回退取 `status_detail.duration_sec`；「一键填入“查进度”」仅在找到编辑器、当前草稿为空且 `injecting===false` 时填入，不自动发送 |
| **P1-3** | 静默时长缺少首次基线与连续观测口径，不应算入 `status.json`/`codex_report.md` | 仅监控 `codex_stdout.jsonl` 与 `codex_stderr.log`；`runs_viewer.py` 列表与详情共用按 `(run_id, file)` 的内存 `(size, last_change_monotonic)` 基线，首次采样返回 `null`（未知），仅连续观测无增长 ≥600s 才亮琥珀色徽章；`exec-check` 同步返回基于文件状态的观测辅助字段 |
| **P1-4** | `exec-cancel` 在 SQLite 写锁内无超时执行 `taskkill` 阻塞请求线程与写锁 | 为 `kill_process_tree` 及 WSL 清理增加显式子进程超时；**释放 SQLite 写锁后再执行 OS 进程树终止**，清理完成后再开短事务回写 `cleanup_state`；`runs_viewer.py` 对同一 `(source, id)` 合并并发取消请求，超时后重读权威状态返回 |
| **P1-5** | 真实 run 仅少数有后缀、缺显式链 ID 与 `pipeline:<key>` 接线 | `exec-launch` 新增可选 `--chain-id`（本地 Skill 与网页端均可传入）；`chain_key` 优先级：① 显式 `chain_id` → ② `caller_scope` 中的 `pipeline:<key>` → ③ 同 `(source, caller_scope, workspace_key)` 且存在精确主记录时的兼容后缀剥离（含 `_r1/_r2/_r3/_s2/_build/_audit/_fix/_verify`）→ ④ 独立 `source:id`；先执行搜索与来源筛选再分组 |
| **P1-6** | `pytest` 不会执行 `test_hardening_v3.py`（无 `test_*` 函数） | 验收命令显式包含 `python -B tests/test_hardening_v3.py`，再运行 `pytest tests/test_hardening_v4.py tests/test_commander_v45_enhancements.py`，保持 `pipeline_runner.py` 现有回执契约不变 |
| **P2** | `chrome.alarms` 周期兼容性 | 统一采用 60 秒（`periodInMinutes: 1`），全版本 Chrome MV3 兼容，验收不写准点强断言 |

---

## 三、四大模块精简落地规格

### 模块 1：全量状态接口 + MV3 完成通知与悬浮球角标（`runs_viewer.py`、`chrome-extension/`）
- `runs_viewer.py` 新增只读 `GET /api/web-status?since_ts=<float>&origin=<all|web|desktop>`：返回全量活跃统计（`running` / `starting` / `queued`）、`server_ts` 与 `since_ts` 之后进入终态的任务摘要（含 `id`、`source`、`channel`、`model`、`effort`、`state`、`duration_sec`、`finished_ts`）；该只读接口保留 `chrome-extension://` CORS（不含任何 CSRF token）。
- `chrome-extension/manifest.json`（`1.0.16`）仅增量加入 `"alarms"`、`"notifications"`，打包 `icon.png`。
- `background.js` 顶层注册 `onInstalled` / `onStartup` / `onAlarm` / `onClicked`，固定 1 分钟 `chrome.alarms` 串行拉取 `/api/web-status`：首次成功拉取仅建立 `lastCursorTs` 基线；后续对新终态用稳定 ID `wcc-done-<run_id>` 发桌面通知（展示 `channel`、`model/effort`、终态与耗时），点击跳转 `http://127.0.0.1:18765/web?source=b&run=<run_id>`。
- `content.js` 订阅 `chrome.storage.local` 状态汇总渲染悬浮球状态圆点（运行中/已完成/失败），并在面板底部提供草稿安全保护的「一键填入“查进度”」按钮。

### 模块 2：跨 Win/WSL 对称的 `--queue-on-lock` 轻量排队接力（`commander_cli.py`、`runs_viewer.py`）
- 规范化 `workspace_key(cwd, channel)` 使 `D:\foo` 与 `/mnt/d/foo` 映射同一锁键，实现 Windows 与 WSL Codex 跨通道互斥与排队。
- `commander_state.sqlite3` 新增 `queued_launches` 表，按 `(caller_scope, request_id)` 跨 `queued_launches` 与 `request_receipts` 统一幂等去重，持久化已解析参数与 prompt 正文（含 `channel=win|wsl`、`chain_id`）。
- 仅传 `--queue-on-lock`（必须配显式 `--request-id`）且遇锁时入队并拉起静默 `pythonw.exe` 守候进程 `_queue-waiter`；不传 `--queue-on-lock` 100% 维持原有 `workspace_locked`（exit 2）。
- 仅 FIFO 队首可认领；认领在同一 `BEGIN IMMEDIATE` 事务内校验前序与同锁最近终态均 `succeeded` 且清理确认后转正启动并接管锁；前序失败则记 `aborted_dependency_failed` 退出；`exec-queue-list` 与 `exec-queue-cancel --queue-id <id>`（条件原子更新，不强杀 waiter）对本地 Skill 与网页端统一开放。

### 模块 3：静默时长观测与防 CSRF 一键取消（`runs_viewer.py`、`commander_cli.py`）
- `runs_viewer.py` 维护仅监控 `codex_stdout.jsonl` / `codex_stderr.log` 的内存 `(size, last_change_monotonic)` 基线（通过只读 `seek(0, 2)` 观测），列表与详情共用；首次采样为 `null`，连续静默 ≥600s 亮琥珀色提醒徽章；`exec-check` 同步输出观测辅助字段供 CLI/Skill 读取。
- `commander_cli.py` 修复 `exec-cancel` 在 SQLite 写锁外执行带超时的进程树清理（覆盖 Win `taskkill` 与 WSL 清理），清理后短事务落盘 `cleanup_state`。
- `runs_viewer.py` 对 `/web`（仅规范 `Host == 127.0.0.1:18765`，`localhost` 302 跳转）移除跨源头并加 `Content-Security-Policy: frame-ancestors 'none'`，注入内存随机 `CANCEL_CSRF_TOKEN`；`POST /api/cancel` 严格校验规范 Host、精确 Origin、限长 JSON、常量时间 token、精确 `(source, id)`（仅开放 `b` 与 `queue`），合并并发取消并支持终态 `pending/failed` 的幂等重清；前端 `loadDetail()` 丢弃过期响应并支持 `/web?source=b&run=<id>` 深链直达。

### 模块 4：显式 `--chain-id` 与多轮任务链分组视图（`commander_cli.py`、`runs_viewer.py`）
- `commander_cli.py exec-launch` 增加可选 `--chain-id` 并持久化至 `meta.json` / `runs`；`runs_viewer.py` 按 `chain_id` → `pipeline:<key>` → 严格同 scope/workspace 历史后缀兼容 → `source:id` 生成 `chain_key`。
- 审计页保留默认平铺视图，顶部提供「平铺 / 链路分组」切换（先筛选搜索，再对命中结果分组）。

---

## 四、施工验收清单（`gpt-6.2-sol / medium` 施工并全部通过）

1. **跨通道排队与原子性**：验证 `D:\repo`（win）与 `/mnt/d/repo`（wsl）生成同一 `workspace_key`；验证 `--queue-on-lock` 要求显式 `request_id`、`(caller_scope, request_id)` 跨表幂等、FIFO 队首认领、插队前序 B 失败中止、死进程不抢锁、取消与认领条件更新竞态安全，以及不带参数仍返回 `exit 2 / workspace_locked`。
2. **安全取消与非阻塞清理**：验证 `/web` 与 `POST /api/cancel` 不返回 `Access-Control-Allow-Origin`、`/web` 含 `frame-ancestors 'none'`、`localhost` 跳转；验证无/错 token、错误 Origin/Host、短前缀 ID、Channel A ID 全部拒绝；验证合法取消（`b` 的 win/wsl 与 `queue`）及终态 `pending/failed` 重清通过且不在 SQLite 写锁内阻塞。
3. **状态接口、静默基线与深链/分组**：验证 `/api/web-status` 全量活跃计数与游标增量不漏通知；验证静默首次 `null` 与连续无增长计算；验证 `/web?source=b&run=<id>` 深链直达与 `duration_sec` 回退；验证 `--chain-id`、`pipeline:<key>` 与受限后缀分组且先筛选后分组。
4. **插件与全套回归**：`manifest.json` 合法且打包 `icon.png`；`node --check` 通过 `background.js` 与 `content.js`；草稿非空时不覆盖草稿；全部运行通过：
   - `D:\CodexTasks\quant-manual-mcp\.venv-manual-mcp\Scripts\python.exe -B tests/test_hardening_v3.py`
   - `D:\CodexTasks\quant-manual-mcp\.venv-manual-mcp\Scripts\python.exe -B -m pytest tests/test_hardening_v4.py tests/test_commander_v45_enhancements.py`
