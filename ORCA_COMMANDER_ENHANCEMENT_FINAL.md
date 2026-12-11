# Web Codex Commander 轻量化增强设计方案（终版定稿 · FINAL）

> **编制日期**：2026-12-10  
> **评审基线**：经本地 Codex `gpt-6.2-sol / high` 两轮交叉评审（R1 `20261211_083109_54998cbb_commander_v45_review_r1` + R2 `20261211_083839_6bcfd57a_commander_v45_review_r2`）与网页端 Gemini 收敛定稿，已闭合两轮全部 P0/P1/P2 问题。  
> **目标仓库**：`D:\CodexTasks\web-codex-commander`  
> **施工模型**：本地 Codex `gpt-6.2-sol / medium`（`win` 通道，`build` 模式）。  
> **安全红线**：绝不触碰量化交易端口 `8001` / `8003` 或任何量化策略目录，绝不破坏运行中的其他任务状态，绝不执行 `git commit` / `git push`。

---

## 一、核心架构定调：Win/WSL 双通道对称 + 本地 Skill 共用底座

1. **所有核心能力下沉 `commander_cli.py` + `runs_viewer.py`**：
   - `--queue-on-lock`、`exec-queue-list`、`exec-queue-cancel`、`--chain-id`、`exec-check` 输出观测字段与 `/api/web-status` 均作为标准 CLI/API 能力提供，由 Windows Python 入口统一调度 `win` 与 `wsl` 双通道，通过 `--caller-scope` 区分网页端（`local_cli`）、本地 Skill 与 `pipeline:<key>`，让网页插件与本地 Skill 共用同一套底座与 SQLite 状态库。
2. **兼容旧锁的跨通道规范化 `workspace_key`（闭合 R2 P0）**：
   - **保留现有 WSL 原生路径旧键格式**（如 `/home/wjc/repo` 保持原键不加 `wsl:` 前缀，确保与存量运行中旧锁 100% 兼容）；
   - 普通 Windows 盘符路径（`D:\foo`）与对应 WSL 挂载路径（`/mnt/d/foo`）继续统一归一为小写标准键（`d:\foo`）；
   - **补齐 Windows 扩展路径前缀归一**：剥离 `\\?\` 盘符前缀（如 `\\?\D:\foo` → `d:\foo`），消除同目录双键缺口；锁键折叠与 `to_wsl_path()` 执行可用性分开校验。
   - **保留 v4 旧回执哈希兼容性**：未传 `--chain-id` 时不改变既有 `payload_hash` 计算字段集合，`pipeline_runner.py` 仍仅把带 `run_id` 的成功派发视为已受理。

---

## 二、四大模块终版施工规格

### 模块 1：全量状态游标接口 + MV3 完成通知与悬浮球角标
**涉及文件**：`commander_cli.py`、`runs_viewer.py`、`chrome-extension/manifest.json`、`chrome-extension/background.js`、`chrome-extension/content.js`、`chrome-extension/icon.png`

1. **终态时间戳落盘（闭合 R2 P1-1）**：
   - `commander_cli.py:736` 在 worker/cancel 写入终态（`succeeded` / `failed` / `timed_out` / `cancelled` / `finished_unverified`）时统一落盘 `finished_ts`（浮点 Unix 时间戳，兼容已有 `duration_sec`）。
2. **轻量 `/api/web-status` 全量状态与复合游标接口**：
   - `runs_viewer.py` 新增只读 `GET /api/web-status?since_ts=<float>&since_id=<str>&origin=<all|web|desktop>`：返回全量活跃计数 `{running, starting, queued}`、`server_ts`、以及按 `(finished_ts, id)` 严格大于游标 `(since_ts, since_id)` 排序的增量终态列表（含 `id`、`source`、`channel`、`model`、`effort`、`state`、`duration_sec`、`finished_ts`），不受 25 条创建窗口截断影响；该只读接口允许 `chrome-extension://` CORS（不含 CSRF token）。
3. **MV3 插件通知与悬浮球角标**：
   - `manifest.json`（`1.0.16`）仅增量添加 `"alarms"`、`"notifications"`，打包本地 `icon.png`。
   - `background.js` 在顶层注册监听、固定 60 秒 `chrome.alarms`（`periodInMinutes: 1`）、串行轮询 `/api/web-status`：首次成功拉取只建 `(lastCursorTs, lastCursorId)` 基线不弹窗；后续先记录有界 `notifiedIds` 与游标至 `chrome.storage.local` 并使用稳定通知 ID `wcc-done-<run_id>` 发系统通知（展示 `channel`、`model/effort`、终态与耗时，引用 `icon.png`），点击打开 `http://127.0.0.1:18765/web?source=b&run=<run_id>`。
   - `content.js` 订阅 `chrome.storage.local` 渲染悬浮球状态圆点（运行中/已完成/失败），面板底部增加「一键填入“查进度”」按钮（仅在找到编辑器、草稿为空且 `injecting===false` 时填入，绝不自动发送）。

### 模块 2：跨 Win/WSL 对称的 `--queue-on-lock` 轻量排队接力
**涉及文件**：`commander_cli.py`、`runs_viewer.py`

1. **默认完全向后兼容**：不传 `--queue-on-lock` 时遇锁仍严格返回 `exit 2 / workspace_locked`；传 `--queue-on-lock` 时必须提供显式 `--request-id`（默认直接启动仍允许空 ID）。
2. **统一 `(caller_scope, request_id)` 跨表幂等与 `queued_launches` 表**：
   - 在 `commander_state.sqlite3` 新增 `queued_launches` 表，按 `(caller_scope, request_id)` 跨 `queued_launches` 与 `request_receipts` 统一校验 `payload_hash`（一致则幂等返回原记录，冲突报 `request_mismatch`），冻结已解析参数与 prompt 正文（含 `channel=win|wsl`、`chain_id`）。
   - 入队返回清晰 JSON 契约（`receipt_status: "queued"`, `queue_id`, `depends_on_run_id`, `workspace_key`, `channel`, `caller_scope`）并启动静默自清理 `pythonw.exe` 守候进程 `_queue-waiter`。
3. **FIFO 队首单事务认领 + 死进程保护 + 条件原子取消**：
   - 同 `workspace_key` 仅 FIFO 队首（`ORDER BY created_ts ASC, queue_id ASC`）可认领；
   - 认领在单个 `BEGIN IMMEDIATE` 事务中完成：检查锁释放 + 重验 `depends_on_run_id` 及同锁最近终态 run 均为 `succeeded` 且 `cleanup_state in ('verified', 'not_needed')` -> 写入 `runs` & `request_receipts`、接管 `workspace_locks` 并更新 `queued_launches`（`status='launched'`, `launched_run_id`）。
   - 若前序或同锁最近终态为非成功态，更新 `aborted_dependency_failed` 并退出；若检测到锁持有 worker PID 已死但状态未对账，保留原锁不抢跑。
   - 新增 `exec-queue-list [--caller-scope ...]` 与 `exec-queue-cancel --queue-id <id>`（使用 `UPDATE queued_launches SET status='cancelled' WHERE queue_id=? AND status='queued'` 与认领竞争；取消胜出则 waiter 自退，认领胜出则返回 `already_launched` 与 `launched_run_id`）。
   - `runs_viewer.py` 的 `/api/runs` 同步展示 `source="queue"` 排队记录。

### 模块 3：静默观测与防 CSRF 非阻塞一键取消
**涉及文件**：`runs_viewer.py`、`commander_cli.py`

1. **静默时长观测口径（闭合 R2 P1-3）**：
   - `runs_viewer.py` 列表与详情共用按 `(run_id, file)` 的内存 `(size, last_change_monotonic)` 基线，**仅监控 `codex_stdout.jsonl` 与 `codex_stderr.log`**（只读 `seek(0, 2)` 观测增长）；首次观测返回 `null`（未知），仅当 `state == 'running'` 且连续观测无增长 `>= 600s` 时亮琥珀色提醒徽章（不自动杀进程）。
   - `commander_cli.py exec-check` 同步返回基于上述两文件的只读观测字段：`output_bytes`、`last_output_mtime`（及无连续基线时的 `last_output_age_sec: null`），供本地 Skill 持有采样基线或直接读取。
2. **写锁外限时进程清理（闭合 R2 提醒 3 & P1-4）**：
   - `commander_cli.py exec-cancel` 先在短 `BEGIN IMMEDIATE` 事务内落盘 `cleanup_state='pending'`，**释放 SQLite 写锁后**执行带显式超时的 OS/WSL 进程树清理（`kill_process_tree` 及 WSL 子进程清理确认），再开短事务回写最终 `cleanup_state`（回写前重读权威状态）。
3. **全 HTML 路由统一防 CSRF 与精确取消（闭合 R2 P0-3 & P0-4）**：
   - 拆分 CORS：`/api/capture` 与只读 `/api/web-status` 保留所需 CORS；**所有承载 HTML/token 的路由（`/`、`/index.html`、`/web`、`/web/`、`/desktop`、`/desktop/`）与 `POST /api/cancel` 严禁返回 `Access-Control-Allow-Origin`**，HTML 路由统一加 `Content-Security-Policy: frame-ancestors 'none'`。
   - 访问 `localhost:18765` 自动 302 跳转至规范 `http://127.0.0.1:18765`；仅规范 `Host == 127.0.0.1:18765` 注入内存随机 `CANCEL_CSRF_TOKEN`。
   - `POST /api/cancel` 严格校验规范 `Host`、精确 `Origin == http://127.0.0.1:18765`、限长 JSON 对象、常量时间 `X-WCC-Cancel-Token`、精确完整 `(source, id)`（跳过 CLI 前缀模糊匹配，首版仅开放 `source=b` 的 win/wsl 与 `source=queue`，Channel A 保持拒绝）；对同一 `(source, id)` 合并并发取消，超时后重读权威状态返回。
   - 前端 `loadDetail()` 丢弃过期乱序响应，确认框与 POST 绑定同一完整 `(source, id)`；凡 `cleanup_state in ('pending', 'failed')`（含已终态）均展示幂等重清按钮；支持 `/web?source=b&run=<id>` 深链直达，终态耗时回退取 `status_detail.duration_sec`。

### 模块 4：显式 `--chain-id` 与多轮任务链分组视图
**涉及文件**：`commander_cli.py`、`runs_viewer.py`

1. `exec-launch` 新增可选 `--chain-id`（持久化至 `meta.json` 与 `runs`，不传时不改变旧 v4 回执哈希）。
2. `runs_viewer.py` 按优先级生成 `chain_key`：① 显式 `chain_id` → ② `caller_scope` 中的 `pipeline:<key>` → ③ 同 `(source, caller_scope, workspace_key)` 且存在精确主记录时的受限后缀剥离（`_r1/_r2/_r3/_s2/_build/_audit/_fix/_verify`）→ ④ 独立 `source:id`。
3. 审计页默认保持平铺视图，顶部提供「平铺 / 链路分组」切换，严格先执行搜索与来源筛选再对命中结果分组。

---

## 三、施工验收命令与必过清单（`gpt-6.2-sol / medium` 施工并全部实测通过）

1. **新增完整测试文件 `tests/test_commander_v45_enhancements.py`**，逐项实测覆盖：
   - 跨通道 `workspace_key` 兼容（`D:\repo` == `/mnt/d/repo` == `\\?\D:\repo`，且 `/home/wjc/repo` 保留旧键不漏查旧锁）；
   - `--queue-on-lock` 显式 `request_id` 要求、`(caller_scope, request_id)` 跨表幂等、FIFO 队首认领、插队 B 失败中止、死进程不抢锁、取消与认领条件原子竞态、默认不带参数仍返回 `exit 2 / workspace_locked`；
   - `/web`（含 `/index.html`、`/desktop`）与 `POST /api/cancel` 无 CORS + `frame-ancestors 'none'` + `localhost` 302 跳转；无/错 token、非法 Origin/Host、短前缀 ID、Channel A ID 全拒绝；合法取消（`b` win/wsl 与 `queue`）及终态 `pending/failed` 重清通过且不占 SQLite 写锁；
   - `/api/web-status` 全量活跃计数与 `(finished_ts, id)` 复合游标增量；静默基线首次 `null` 与连续无增长计算；`exec-check` 输出观测字段；`/web?source=b&run=<id>` 深链与 `duration_sec` 回退；`--chain-id`、`pipeline:<key>`、受限后缀与先筛后分组。
2. **插件与全套回归命令（必须全部通过，0 失败）**：
   - `node --check chrome-extension/background.js` 与 `node --check chrome-extension/content.js` + `manifest.json` 合法性及 `icon.png` 存在性校验；
   - `D:\CodexTasks\quant-manual-mcp\.venv-manual-mcp\Scripts\python.exe -B tests/test_hardening_v3.py`
   - `D:\CodexTasks\quant-manual-mcp\.venv-manual-mcp\Scripts\python.exe -B -m pytest tests/test_hardening_v4.py tests/test_commander_v45_enhancements.py`
