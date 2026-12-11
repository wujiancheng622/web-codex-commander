# `web-codex-commander` v4 最终综合改造施工规格书

> **编写日期**：2026-12-08  
> **综合依据**：汇总 **网页端 Pro 独立架构评审**（R1–R4 / T01–T14）与 **本地 Codex (`gpt-6.2-sol · max`) 实测评审**（ARC-01..ARC-09）双方共识，收敛为可直接编码与自动化验收的最小稳健规格。  
> **施工范围**：本轮一次性落地 **Stage 1（可靠派发 + 可信结案）** 与 **Stage 2（最小线性持久化流水线推进器）**，同步补齐对应自动化回归测试；**不改动**生产仓库（`quant-manual-mcp`、`strategy_research_pipeline`、QMT 8001/8003、正式 `strategies.sqlite3`、`inbox`），不执行 `git push`。

---

## 一、双模型评审共识与裁撤清单

### 明确砍掉 / 后置（本轮不做）
1. **砍掉**：4KB 固定分段字数硬限（实测 `4,803` 字节中文通过 stdin 完整送达；T3 的 4KB 仅针对 app-server `additionalContext`）、26% 收益承诺、通用 DAG 死锁检测、自动文件回滚与隐藏 Git 引用快照。
2. **后置到后续阶段**：`--resume-session`（待 Stage 1/2 稳定后再补归属校验与实机续接验收）、`--worktree` 隔离（需先解决非 Git 目录与未提交源码基点问题）、Chrome 扩展侧栏实时读本地进度（MV3 扩展无权直读本地磁盘）。

### 本轮必须落地的核心改进（双模型高度一致）
- **R1（可靠派发与工作区互斥）**：单一本地 SQLite 状态库（`commander_state.sqlite3`）原子认领请求 + 规范化 `payload_hash` + 写入工作区独占锁 + `finished_unverified` 终态 + 补齐子进程验活与 Win32 权限拒绝边界。
- **R3（可信门禁与逐问题仲裁）**：`gate_eval.py` v4 改为逐 `issue_id + target_snapshot_hash` 仲裁绑定、强制执行预算上限且按动作去重、严格规范化 `waivers.json` 相对路径匹配，杜绝全局 `REFUTED` 覆盖未仲裁项。
- **R2（最小线性流水线推进器）**：新增 `pipeline_runner.py`（明确声明为**按需推进模式** `init / advance / status / resolve-human`），线性步骤 Checkpoint + 输入/输出清单与哈希失效传播 + 基础设施连续 3 次启动失败熔断（与人工取消/业务失败严格分离）+ 条件式 `WAITING_HUMAN`（强制关联写进程清理后方可挂起）。

---

## 二、Stage 1 详细施工规格：`commander_cli.py`（v3.3）+ `gate_eval.py`（v4）

### 2.1 单一本地 SQLite 状态库（`D:\CodexTasks\web-codex-commander\commander_state.sqlite3`）
在 `commander_cli.py` 中使用 Python 内置 `sqlite3`（开启 `WAL`、`busy_timeout=5000`、`BEGIN IMMEDIATE` 事务）维护最小 3 张表（`runs/<run_id>/meta.json` 与 `status.json` 保留为只读导出视图，SQLite 为唯一并发写权威）：

1. **`request_receipts`**：
   - 主键 / 唯一约束：`UNIQUE(caller_scope, request_id)`（默认 `caller_scope='local_cli'`）。
   - 字段：`caller_scope`, `request_id`, `operation`, `payload_hash`, `run_id`, `status` (`claimed` / `launched` / `failed`), `created_ts`, `updated_ts`。
   - **规范化 `payload_hash`**：使用 `json.dumps(..., sort_keys=True, separators=(',', ':'), ensure_ascii=False)` 对以下有效语义字段计算 SHA-256：
     `schema_version` (`"v4"`), `channel`, `cwd`（Windows 规范化 `os.path.normcase(os.path.abspath(...))`；WSL 规范化 POSIX 路径）, `model`, `effort`, `deadline`, `permission_profile`, `task_mode`（默认 `"default"`，支持 `review`/`build`/`research`）, `prompt_sha256`（实际 UTF-8 字节的 SHA-256，不修改正文空白）。
   - **查重顺序修正**：**先读取并校验 prompt 与全部有效参数，再进入 SQLite `BEGIN IMMEDIATE` 事务原子查重+占位**。
     - 命中同 `(caller_scope, request_id)` 且 `payload_hash` 一致：返回 `launched: False, deduplicated: True` 与原 `run_id` / 状态；
     - 命中但 `payload_hash` 不一致：立即抛出 `CliError('request_mismatch', ..., exit_code=2)`，绝不启动新进程也不返回旧结果。
2. **`workspace_locks`**：
   - 主键：`workspace_key`（规范化后的 `cwd` 路径）。
   - 字段：`workspace_key`, `owner_run_id`, `owner_pid`, `owner_ctime`, `state` (`active` / `cleanup_pending`), `acquired_ts`, `updated_ts`。
   - **写入互斥规则**：
     - 仅当 `task_mode != 'readonly'` 时（或显式需要写保护，默认 `default`/`build` 视为写任务；`review`/`readonly` 可并行不占写锁）在同一个 `BEGIN IMMEDIATE` 事务中检查 `workspace_locks`；
     - 若存在已有 `owner_run_id`，实时核验其 `status.json` 与进程状态：
       - 若其仍处于 `starting` / `running`、或 `cleanup_state in ('pending', 'failed')`、或进程存活不可验证（`ctime_unreadable`），**拒绝新写任务进入**，返回 `CliError('workspace_locked', ..., exit_code=2)`（携带阻塞 `owner_run_id`）；
       - 若其已进入终态且 `cleanup_state in ('not_needed', 'verified')` 且进程已确认退出，则允许原子替换锁归属。
     - 任务正常完成或 `exec-cancel` 核验清理完毕时释放对应 `workspace_locks` 记录。
3. **`runs` 索引表**（轻量记录 `run_id`, `request_id`, `workspace_key`, `task_mode`, `state`, `cleanup_state`, `session_id`, `created_ts`, `updated_ts`），便于快速查询与恢复对账。

### 2.2 进程验活、`finished_unverified` 与文案修正（`commander_cli.py`）
1. **`is_pid_alive()` 修复 Win32 句柄分支**：
   - 调用 `OpenProcess` 返回 `0` 时检查 `ctypes.get_last_error()`：若为 `ERROR_ACCESS_DENIED (5)`，返回 `(True, 'ctime_unreadable')`（存活不可验证），**禁止误判为 `exited`**；仅在 `ERROR_INVALID_PARAMETER (87)`（进程不存在）或 `GetExitCodeProcess != STILL_ACTIVE` 时返回 `(False, 'exited')`。
2. **`exec-check` 同时核验子进程**：
   - 当 `status.json` 中存在 `child_pid` 与 `child_ctime` 时，`exec-check` 在只读返回中同步补充 `child_pid_alive` 与 `child_pid_status`，不遗漏孤儿子进程。
3. **新增 `finished_unverified` 终态**：
   - 将 `finished_unverified` 加入 `TERMINAL_STATES`；
   - 在 `cmd_exec_worker` 中：
     - 仅当 `proc.returncode == 0` AND `turn_completed is True` AND `final_msg is not None` AND `len(final_msg.strip()) > 0` 时，才记为 `succeeded`；
     - 当 `proc.returncode == 0` 但缺 `turn_completed` 或 `final_msg` 为空/纯空白（0 字节报告）时，记为 **`finished_unverified`**（绝不记为 `succeeded`）；
     - 其他非零退出或异常记为 `failed`。
4. **新增 `--task-mode` 参数**（`default` / `build` / `review` / `readonly`，默认 `default`）与 `--caller-scope`（默认 `local_cli`），均纳入 `payload_hash`。
5. **修正 `protected_ro` 错误文案**：移除把 `worktree` 与 `isolated container` 并列的误导表述，明确说明 Worktree 不是 OS 安全沙箱，受保护只读任务应走 Channel A 沙盒。

### 2.3 门禁引擎 `gate_eval.py`（升级至 v4）
1. **逐问题、逐快照仲裁绑定（修复全局 `REFUTED` 绕过漏洞）**：
   - 新增 `--arbitration-file <path_to_json>` 参数，接受结构化仲裁记录列表：
     ```json
     {
       "decisions": [
         {
           "issue_id": "F1",
           "snapshot_hash": "<target_snapshot_hash>",
           "outcome": "CONFIRMED | REFUTED | UNRESOLVED",
           "evidence": "<file:line or command output ref>",
           "action_id": "<optional unique idempotency key>"
         }
       ]
     }
     ```
   - 仅当某条待仲裁 P0/P1 存在**同 `issue_id` 且同 `snapshot_hash`（与本次 `snap_hash` 一致）且 `evidence` 非空**的合法决定时，才按该决定结案：
     - `REFUTED`：将该条移入 `arbitrated_refuted`（其余未覆盖的 P0/P1 仍留在 `needs_internal_arbitration`，绝不因 F1 被驳回而放行 F2！）；
     - `CONFIRMED`：移入 `arbitrated_confirmed`，触发 `FAIL_FIX_REQUIRED`（exit 1）；
     - `UNRESOLVED`：移入 `arbitrated_unresolved`，触发 `HOLD_UNRESOLVED`（exit 5）。
   - 兼容保留 `--arbitration-outcome`（仅当同时传 `--arbitration-issue <id>` 和 `--arbitration-snapshot <hash>` 时允许单条绑定，否则直接报 `INPUT_ERROR` exit 3，彻底封死无绑定全局 `REFUTED`！）。
2. **强制执行预算上限 + 动作去重**：
   - 当提供 `--session-file` 时：
     - 每次修复/仲裁消费预算必须基于去重键（`action_id` 或 `snapshot_hash + verdict + sorted(issue_ids)`），重复查询同一快照与同一结果**不重复累加轮次**；
     - 当已有 `repair_rounds >= MAX_REPAIR_ROUNDS (2)` 且本次仍需修复（`FAIL_FIX_REQUIRED`），或 `arbitration_rounds >= MAX_ARBITRATION_ROUNDS (1)` 且仍有未结案仲裁（`ESCALATE_INTERNAL_ARBITRATION`）时，**强制裁决为 `HOLD_UNRESOLVED`（exit 5）**并在输出中标记 `budget_blocked: true`；
     - 若同一 `session_file` 被用于不同 `profile`，直接报 `INPUT_ERROR`（exit 3），防止跨 profile 混用会话。
3. **严格 `waivers.json` 相对路径匹配**：
   - 将 `file_and_line` 中的路径规范化为相对于 `target_dir` 的 POSIX 路径，仅当其精确等于 `scope` 或位于 `scope/` 前缀下时才匹配，杜绝 `other_repo/commander_cli.py` 误命中 `commander_cli.py` 豁免。
4. **明确 `quant_strategy` 定位**：
   - 在输出中增加 `scope_note`：注明 `quant_strategy` 仅覆盖基础工程预检（语法与禁交易端口），不替代正式 V1 策略账本与 `result_tier` 验收。

---

## 三、Stage 2 详细施工规格：最小线性持久化流水线 `pipeline_runner.py`

在 `D:\CodexTasks\web-codex-commander\pipeline_runner.py` 实现一个**轻量、无常驻进程、显式按需推进（On-Demand）**的线性多阶段流水线推进器，状态持久化在同一 SQLite 数据库（或独立表 `pipelines` / `pipeline_stages` / `pipeline_events`，建议复用 `commander_state.sqlite3` 以保证单一事实库）：

### 3.1 子命令接口（全部输出严格 JSON）
- `init --pipeline-key <key> --spec-file <pipeline_spec.json>`：
  - 幂等初始化一条线性流水线（同 `pipeline_key` + 同 `spec_hash` 返回已有流水线；同 `key` 异 `spec_hash` 报 `spec_mismatch` exit 2）；
  - 冻结 `pipeline_definition_version`、`spec_hash` 与有序 `stages` 列表（每阶段定义 `stage_id`, `kind`: `shell` | `codex_exec` | `gate_eval` | `manual_mcp_ref` | `human_gate`, `inputs`: 文件路径列表, `expected_outputs`: 文件路径列表, `config`: 阶段参数）。
- `advance --pipeline-key <key>`：
  - 按顺序检查各阶段 Checkpoint：
    - 若某已完成阶段的 `input_manifest_hash` 变化、或 `expected_outputs` 缺失/哈希变化，**自动使该阶段及所有下游阶段失效（`invalidated`）并从该阶段重跑**；
    - 若当前阶段为 `WAITING_HUMAN`，直接返回当前待决问题与绑定版本，不推进；
    - 若当前阶段为 `CIRCUIT_BROKEN` 或 `HOLD_TECHNICAL`，拒绝盲目自动重试，返回具体阻断原因与人工/恢复指令；
    - 若当前阶段为 `human_gate`（条件分支）：进入 `WAITING_HUMAN` 前强制检查上游/同工作区无活跃写进程（否则返 `HOLD_TECHNICAL`）；
    - 正常推进执行当前阶段（支持 `shell` 只读/测试命令、`codex_exec` 调用 `commander_cli.py`、`gate_eval` 调用 `gate_eval.py`、`manual_mcp_ref` 登记外部 `task_id` 与 `result_tier` 供核验），落盘 `attempt_id`、`output_manifest_hash` 与结果回执。
- `resolve-human --pipeline-key <key> --stage-id <id> --decision <choice> --expected-spec-hash <hash> [--note <text>]`：
  - 校验 `spec_hash` 一致后才解除 `WAITING_HUMAN` 阻塞（版本变化则拒收，防旧决定授权新版本）。
- `status --pipeline-key <key>`（严格只读）：
  - 返回流水线总状态（`READY` / `RUNNING` / `WAITING_RECEIPT` / `WAITING_HUMAN` / `HOLD_TECHNICAL` / `CIRCUIT_BROKEN` / `COMPLETED`）、每阶段状态、输入输出哈希、基础设施失败计数与当前待办。
- `reset-circuit --pipeline-key <key> --reason <text>`：
  - 有审计记录地解除熔断并保留历史计数（`circuit_reset_history`），供环境恢复后继续推进。

### 3.2 熔断与等待分类铁律
- 维护独立的 `infra_failure_count`（默认上限 `3` 次 -> `CIRCUIT_BROKEN`）：
  - **计入**：进程启动失败、通道不可达、未产生有效回执的底层异常；
  - **绝不计入**：人工取消（`cancelled`）、门禁/单测正常发现业务缺陷（`FAIL_FIX_REQUIRED`）、待仲裁（`ESCALATE_INTERNAL_ARBITRATION`）、证据不足挂起（`HOLD_UNRESOLVED`）。

---

## 四、自动化验收测试矩阵（`tests/test_hardening_v4.py`）

保留并更新原有 `tests/test_hardening_v3.py`（确保旧检查兼容 v1.0.11 与 `default=3600`），并新增 `tests/test_hardening_v4.py` 覆盖以下必测项（全部使用临时目录与无害本地脚本，不触碰生产仓库）：
1. **T01 强幂等**：同 `request_id` + 同参 -> `deduplicated=True`；同 `request_id` + 改 prompt/effort/cwd -> `request_mismatch`（exit 2）。
2. **T02 写入互斥**：同一 `cwd` 已有活跃写锁或未清理终态（`cleanup_state=failed`）时，新 `request_id` 写任务被 `workspace_locked`（exit 2）拒绝；只读模式（`--task-mode review`）不阻塞。
3. **T03 `finished_unverified`**：模拟 worker 退出码 `0` + `turn.completed` + 空正文 -> 落盘 `state=finished_unverified`（非 `succeeded`）。
4. **T04 逐问题仲裁绑定**：2 条 P1（F1、F2）时，仅对 F1 传 `REFUTED`（匹配快照）-> 仍返回 `ESCALATE_INTERNAL_ARBITRATION`（exit 2，F2 未被放行）；传不匹配快照的 `REFUTED` -> 无效；无绑定全局 `--arbitration-outcome REFUTED` -> `INPUT_ERROR`（exit 3）。
5. **T05 强制预算与去重**：同一快照重复评估不重复累加 `repair_rounds`；预算耗尽后强制返回 `HOLD_UNRESOLVED`（exit 5，`budget_blocked=True`）；跨 profile 复用 session -> `INPUT_ERROR`（exit 3）。
6. **T06 严格 Waiver 路径**：`other_repo/commander_cli.py:10` 不命中 `scope="commander_cli.py"` 豁免；`commander_cli.py:10` 精确命中。
7. **T07 流水线 Checkpoint 失效传播**：3 阶段线性流水线跑完后修改第 1 阶段输入文件，再次 `advance` 自动失效并重跑受影响阶段；未改输入时 `advance` 幂等跳过已完成阶段。
8. **T08 流水线熔断与人工卡点**：连续 3 次基础设施启动失败触发 `CIRCUIT_BROKEN`；人工取消与业务失败不触发熔断；`human_gate` 挂起后，`resolve-human` 带错 `spec_hash` 被拒绝，带正确 `spec_hash` 放行并完成流水线。
