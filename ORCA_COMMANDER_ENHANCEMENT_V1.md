# Web Codex Commander 轻量化增强设计方案（借鉴 Orca 体验与调度细节 · V1 草案）

> **编制日期**：2026-12-10  
> **目标仓库**：`D:\CodexTasks\web-codex-commander`（基于 v4 现有底座：`commander_cli.py`、`runs_viewer.py`、`pipeline_runner.py`、`chrome-extension/`）  
> **核心原则**：保持“Chrome 轻插件 + 本机 `127.0.0.1:18765` 轻量审计服 + SQLite 状态”无重型桌面端架构，坚决不引入 PTY 终端模拟、跨机联邦与自由 Agent 邮箱；只补齐日常实战中最痛的 4 个高频体验与调度缺口，且 100% 兼容现有 `commander_cli.py` / `runs_viewer.py` / `test_hardening_v3.py` / `test_hardening_v4.py` 契约。

---

## 一、四大增强模块详细设计（经 Gemini 预审去坑版）

### 模块 1：任务完成主动桌面通知 + 插件悬浮球状态角标（`chrome-extension/` + `runs_viewer.py`）
**借鉴来源**：Orca `worker-status-notice.ts` 与系统完成通知。

1. **Manifest V3 权限与生命周期安全**：
   - `chrome-extension/manifest.json` 仅最小增量新增 `"alarms"`、`"notifications"` 权限，不申请额外网站权限；版本号升至 `1.0.16`。
   - **规避 MV3 Service Worker 休眠坑**：在 `background.js` 中使用 `chrome.alarms`（活跃期每 0.5–1 分钟触发一次）拉取 `http://127.0.0.1:18765/api/runs?limit=25&origin=web`，**所有已通知状态映射（`seenRunStates`）持久化到 `chrome.storage.local`**（绝不放内存 Map），避免 Service Worker 唤醒重建后对历史终态重复弹窗；首次安装/初始化只建立基线快照，不对历史已完成任务弹窗。
2. **终态变更通知与一键跳转**：
   - 当某任务从 `starting` / `running`（或 `queued`）跃迁至终态（`succeeded` / `failed` / `timed_out` / `cancelled` / `finished_unverified`）时，调用 `chrome.notifications.create` 推送系统通知，包含任务短名、模型/强度、终态与耗时；点击通知直接打开 `http://127.0.0.1:18765/web?run=<run_id>`。
3. **Gemini 网页侧边栏悬浮球角标与一键回填**：
   - `content.js` 订阅 `chrome.storage.local` 的活跃汇总（`runningCount`、`queuedCount`、`latestCompleted`），在折叠悬浮球上显示状态小圆点（运行中琥珀色呼吸点 / 刚完成绿色点 / 失败红色点），并在面板底部透明审计区增加「一键填入“查进度”」快捷按钮（仅写入输入框不强行自动发送，把发送控制权留给用户）。

### 模块 2：同仓库 `workspace_locked` 轻量排队接力（`commander_cli.py` + `runs_viewer.py`）
**借鉴来源**：Orca `dispatch-context` 排队与前序门禁接力。

1. **100% 保持默认向后兼容**：
   - 未传 `--queue-on-lock` 时，`exec-launch` 遇锁仍严格返回 `workspace_locked`（退出码 `2`），不改变任何既有行为与测试。
2. **显式 `--queue-on-lock` 与 SQLite `queued_launches` 表**：
   - 在 `commander_state.sqlite3` 新增精简表 `queued_launches(queue_id PRIMARY KEY, request_id UNIQUE, payload_hash, workspace_key, depends_on_run_id, status, max_wait_sec, launch_args_json, launched_run_id, error_message, waiter_pid, waiter_ctime, created_ts, updated_ts)`。
   - 当 `--queue-on-lock` 命中 `workspace_blocker()` 返回活跃 `owner_run_id` 时：
     - 原子写入 `queued_launches`（`status='queued'`，`depends_on_run_id=owner_run_id`，默认 `--queue-max-wait 3600`），并复用相同 `request_id + payload_hash` 幂等去重；
     - 启动一个静默自清理的 `pythonw.exe` 守候子进程 `commander_cli.py _queue-waiter --queue-id <id>`，每 15 秒只读轮询 `owner_run_id`：
       - 若 `owner_run_id` 进入 `succeeded` 且 `cleanup_state in ('verified', 'not_needed')`：走正常 `exec-launch` 原子事务抢锁启动；若此时仍被其他新任务占锁则继续等待直至 `max_wait_sec`；启动成功后更新 `status='launched'` 与 `launched_run_id` 并退出；
       - 若 `owner_run_id` 进入非成功终态（`failed` / `timed_out` / `cancelled` / `finished_unverified`）：**绝不覆盖可能损坏的仓库现场**，更新 `status='aborted_dependency_failed'` 并退出；
       - 超时未轮到则更新 `status='queue_timed_out'` 并退出。
   - 新增 `exec-queue-list` 与 `exec-queue-cancel --queue-id <id>`（终止守候进程并标记 `cancelled`）；`runs_viewer.py` 的 `/api/runs` 同步展示 `queued` 状态的排队项（标明正在等待哪个 `depends_on_run_id`）。

### 模块 3：审计面板“距上次输出静默时长”与安全“一键取消”（`runs_viewer.py`）
**借鉴来源**：Orca `worker-model-wait-stalls.ts` + `worker-teardown.md`。

1. **静默时长观测指标（仅提示，不自动强杀）**：
   - `list_channel_b_runs()` 与 `get_run_detail()` 对 `running` 任务计算 `last_output_age_sec` 与 `output_bytes`：综合检查 `codex_stdout.jsonl`、`codex_stderr.log`、`codex_report.md`、`status.json` 的最新有效活动时间与实时文件大小（通过只读打开 `seek(0, SEEK_END)` 避开 Windows NTFS 未刷新的目录元数据缓存误判，若文件大小增长则记录最新观测时间）。
   - 前端列表与详情头部展示“静默时长”；仅当 `state == 'running'` 且 `last_output_age_sec >= 600`（10 分钟）时显示琥珀色提醒徽章，绝不自动杀进程。
2. **防 CSRF 的本机一键取消（`POST /api/cancel`）**：
   - `runs_viewer.py` 启动时在内存中生成随机 32 字节十六进制 `CANCEL_CSRF_TOKEN`，仅注入同源 `/web` 页面 HTML（且对 `GET /api/runs` 等接口不暴露），同时严格限制 `POST /api/cancel`：
     - 必须满足 `Content-Type: application/json`；
     - `Origin` 必须严格为 `http://127.0.0.1:18765`（拒绝空 Origin 与任何第三方站点，防本地 CSRF）；
     - 请求头 `X-WCC-Cancel-Token` 必须与服务端内存 token 常量时间匹配；
     - 严格校验 `source`（`b` / `a` / `queue`）与 `id` 安全正则后，分别调用 `commander_cli.py exec-cancel` / `cancel-task` / `exec-queue-cancel`（带超时），返回真实 `state` 与 `cleanup_state`（如 `verified` / `pending` / `failed`）。
   - 审计页对 `running` / `starting` / `queued` 任务显示「取消任务」按钮（点击弹二次确认框），取消后立即刷新显示 `cleanup_state` 核验徽章；若 `cleanup_state` 为 `pending`/`failed`，允许再次点击幂等重清。

### 模块 4：多轮任务链分组视图（`runs_viewer.py`）
**借鉴来源**：Orca `coordinator-runs` 链路归集（复用本机已有 `request_id` 与 `pipeline_runner.py`）。

1. **确定性链路归集键 `chain_key`**：
   - `/api/runs` 为每条记录附加 `chain_key`（不改原有 `id` / `request_id` 字段）：优先取 `pipeline_key`；否则对 `request_id` 剥离常见阶段后缀（`_r1` / `_r2` / `_r3` / `_build` / `_audit` / `_fix` / `_verify`）得到共享基键；无共享项时独立展示。
2. **平铺 / 链路分组双视图切换**：
   - 审计页左侧列表顶部新增「平铺 / 链路分组」切换按钮（默认平铺保持零学习成本，状态记入 `localStorage`）；链路分组视图按 `chain_key` 将同一轮 `R1 → R2 → Build` 折叠在同一卡片组内，展示链路总耗时与最新步骤终态，且完整保留现有关键词搜索与来源筛选功能。

---

## 二、验收标准（施工后必须全量通过）

1. **后端与排队单元测试（`tests/test_commander_v45_enhancements.py`）**：
   - `--queue-on-lock` 命中占锁时返回 `queued` 并落盘 `queued_launches`；前序 `succeeded` 后自动接力启动并更新 `launched_run_id`；前序 `failed` 时自动中止记 `aborted_dependency_failed` 不启动；`exec-queue-cancel` 干净取消；不带 `--queue-on-lock` 仍严格返回 `workspace_locked`（exit 2）。
   - `POST /api/cancel` 安全护栏测试：无 token、错 token、非法 `Origin`、非 JSON、非法 `run_id` 全部返回 `403`/`400`；合法同源带 token 请求成功调用取消并返回 `cleanup_state`。
   - `last_output_age_sec` 与 `chain_key` 归集单测通过（覆盖 `wcc_xxx_r1` / `wcc_xxx_r2` / `wcc_xxx_build` 正确归为同链、独立任务不误合并）。
2. **插件静态与逻辑检查**：
   - `manifest.json` 合法且仅增 `alarms`/`notifications`；`node --check` 校验 `background.js`、`content.js` 无语法错误；验证状态跃迁通知去重逻辑（SW 重启不重复弹窗、历史任务不弹窗）。
3. **存量全套回归零破坏**：
   - 使用 `D:\CodexTasks\quant-manual-mcp\.venv-manual-mcp\Scripts\python.exe -m pytest` 运行 `tests/test_hardening_v3.py`、`tests/test_hardening_v4.py` 与新增 `tests/test_commander_v45_enhancements.py` 全部通过。
