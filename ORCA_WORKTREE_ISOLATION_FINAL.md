# Web Codex Commander 隔离工作区（Git Worktree）功能设计方案 · FINAL 定稿（v4.6）

> **定稿日期**：2026-12-10（经 3 轮独立 `gpt-6.2-sol / max` 评审 `b3c59888` → `6bc20668` → `3f8c90de` 逐项收口定稿，交付 `gpt-6.2-sol / medium` 施工）  
> **目标仓库**：`D:\CodexTasks\web-codex-commander`（基于 v4.5 底座：`commander_cli.py`、`runs_viewer.py`、`pipeline_runner.py`、`chrome-extension/` 1.0.16）

---

## 0. 首发范围收敛与三条硬不变量

### 0.1 v4.6 首发交付范围（Phase 1）与 Phase 2 硬门禁
- **纳入首发（Phase 1）**：
  1. **Windows 原生受管 Worktree**（含 `D:\...` 及其 `/mnt/<drive>/...` 别名统一解析并路由至 Windows 原生 `git.exe` 与 Windows 受管根）；
  2. **合回基准分支**：仅开放 `ff-only`（零暂存目录、`--ff-only --no-overwrite-ignore`、绑定 8 项冻结快照）；
  3. **清理工作区**：仅安全移除 checkout 并保留分支（不删分支、严禁调用全局 `git worktree prune`）；
  4. **Chrome 扩展（`1.0.17`）按对话 ID 独立记忆 + 显式选择复用**（支持同标签页左侧边栏多对话切换与多标签页并发，取消首发自动迁绑）；
  5. **Viewer 严格 CSP（外置 `/static/app.js` 与 `/static/app.css`）、分路由鉴权与 Worktrees 抽屉**。
- **延后至 Phase 2（首发硬拒绝，exit 2，绝不静默降级）**：
  - WSL 原生 Linux 仓库 worktree → `error.code="wsl_worktree_not_enabled_v46"`；
  - `merge` / `squash` 非快进合并 → `error.code="unsupported_merge_mode_v46"`；
  - `--delete-branch` 自动删分支 → `error.code="delete_branch_not_enabled_v46"`；
  - `--strict-push-sandbox`（OS/网络级强制防外联后端）→ `error.code="strict_push_sandbox_unavailable"`。

### 0.2 三条可执行硬不变量
1. **隔离不可静默降级**：任何携带 `wt=` 或保留前缀 `req=wcc_wt_...` 的派单，必须经 `worktree_routes` 精确绑定 `(caller_scope, request_id) → (repo_key, worktree_id, generation, owner_channel, directive_hash)`，且 `exec-launch` 必须透传匹配的 `--caller-scope`、`--request-id` 与 `--worktree-id`；禁止回退原目录或串用其他 worktree。
2. **统一占用与归属核验**：所有入口（直接派单含 `review`/`readonly`/`build`、旧 `--cwd` 别名、队首认领、流水线可写阶段、创建/合并/清理/恢复）共享同一 SQLite `BEGIN IMMEDIATE` 互斥矩阵；任何存在占用、受管进程树未确认归零、或路径/双向 Git 链接/文件身份/`.wcc_generation` 代次不符的 worktree 禁止变更（`--force` 亦不可绕过）。
3. **后验状态落账**：任何 `merged`、`removed` 或恢复成功回执，必须由操作完成后的真实 Git 后验状态与冻结快照核验支撑；崩溃或未知状态保持 `needs_recovery` / `verification=unknown` 并保留锁。

---

## 一、Chrome 扩展（`1.0.17`）与确定性路由契约

### 1.1 右侧面板、SPA 切对话、后台串行存储与消息校验
- **对话命名空间**：`/app/<id>` → `conv:app:<id>`；`/gem/<gem_id>/<id>` → `conv:gem:<gem_id>:<id>`；空白新建页 → 文档内临时键 `draft:<documentDraftNonce>`（不跨对话或跨标签页共享）。
- **SPA 导航与后台消息鉴权**：
  - `manifest.json` 升至 `1.0.17` 并新增 `"webNavigation"` 权限；`background.js` 监听顶层帧（`frameId === 0`）的 `chrome.webNavigation.onHistoryStateUpdated` 并通知 `content.js`；
  - `background.js` 处理来自页面脚本的每条存储/列表消息前，必须严格校验 `sender.id === chrome.runtime.id`、`sender.frameId === 0` 且 `sender.url` 属于顶层 `https://gemini.google.com` 源，不符则拒绝；
  - `content.js` 在 `visibilitychange`、`focus`、发送前及失败回滚前均实时复核 `location.pathname` 与单调 `navSeq`。
- **串行化 `wccConvWorktrees` 存储与“绑定未恢复”阻断**：
  - 所有读写、版本 CAS 与 **LRU(200)** 淘汰在 `background.js` 串行队列内落盘后再应答；后台重启或条目淘汰后拒绝旧版本号 CAS 写入；
  - 若历史对话绑定被淘汰或读取失败，面板显示**“绑定未恢复”**，并**阻断该对话下所有 Codex 派单提交**（含尚未生成 `wt=` 的提交），直到用户显式重选 `原目录` 或具体工作区。
- **取消首发自动迁绑与安全回滚**：
  - 新建空白页用 `wt=new[:<slug>]` 创建工作区后不做 DOM 猜测迁绑；用户在目标对话下拉列表中显式选择该 `worktree_id` 即完成持久化绑定。
  - 发送失败回滚回调仅在**实时 `location.pathname` 对应对话键未变**、`(navSeq, draftNonce)` 未变且编辑器内容仍等于本次注入文本时才恢复。
- **选择器刷新**：`background.js` 请求 `GET /api/worktrees?view=picker&status=active`，区分 `404`、离线、空列表与所选项已失效（保留置灰项并支持跨页按 `id=<wt_id>` 单查回显），去重并丢弃乱序响应；控件位于现有滚动区、窄窗限宽、提示带 `aria-live="polite"`。

### 1.2 路由胶囊与确定性入口 `worktree-route`
- **胶囊语法**：首行完整匹配（允许前置现有 MCP 行）；原目录保持原有 `req=wcc_<ts>_<rand>` 且无 `wt`。隔离模式**必须成对出现** `req=wcc_wt_<ts36>_<rand>` 与唯一 `wt` 字段（`wt=new`、`wt=new:<slug>` `[A-Za-z0-9_-]{1,32}`、或 `wt=wt_[0-9a-f]{32}`）；拒绝重复、空值、跨行、超长或仅带其一。
- **唯一路由入口 `commander_cli.py worktree-route`**：
  - 入参：`--directive-header <raw_line>`、`--repo <dir>`、`--caller-scope <web_skill|desktop_skill|local_cli>`、可选 `--base <local_branch>`；
  - `--repo` 授权校验必须先在 Windows 原生 Git 下解析真实顶层 checkout 路径与真实 `git_common_dir`，再对照授权仓库根列表核验（禁止借 symlink/junction 绕过）；
  - `manual_mcp` + `wt` 硬拒绝（`incompatible_channel_for_worktree`，exit 2）；校验后写入 `worktree_routes(caller_scope, request_id, repo_key, worktree_id, creation_generation, owner_channel, directive_hash, created_ts)`。
- **一条胶囊对应一次派单的确定性行为表**：

| 场景 | 入参 | 确定性行为与回执 |
|---|---|---|
| 首发创建 | `req=wcc_wt_A`, `wt=new[:slug]`, `--repo R`, `--caller-scope S` | 创建 `W`（代次 `G`），持久化 `(S, wcc_wt_A) → (R, W, G, win)`；随后 `exec-launch --caller-scope S --request-id wcc_wt_A --worktree-id W` 核验三元组精确匹配后在 `W` 启动。 |
| 第 2/3 轮复用 | 新 `req=wcc_wt_B`, `wt=W`, `--repo R`, `--caller-scope S` | 核验 `W` 属 `R`、状态 `active`、身份与代次匹配；持久化 `(S, wcc_wt_B) → (R, W, G, win)`；`exec-launch --caller-scope S --request-id wcc_wt_B --worktree-id W` 独立出回执。 |
| 同请求幂等重试 | 重复 `(S, wcc_wt_A)` + 相同 `directive_hash` | 直接回放原路由/运行回执。 |
| 同请求篡改参数 | 重复 `(S, wcc_wt_A)` + 不同参数 | 返回 `request_id_conflict`（exit 2）。 |
| 错 ID / 漏传 `--caller-scope` / 漏传 `--worktree-id` / 混传 `--cwd` | 任意一项不满足 | 硬拒绝（`worktree_route_mismatch` / `worktree_required_for_wt_request` / `mutually_exclusive_cwd_and_worktree`，exit 2）。 |
| 旧入口切换屏障 | 旧 Skill 仍可能丢掉 `wt`/`wcc_wt_` 的窗口 | 同步升级仓库 `skill_draft_v2.md` 与云端/桌面 Skill，上线前以真机 Gem 验收首发、复用、拒绝分支及旧入口不可降级。 |

---

## 二、SQLite 侧表、互斥矩阵、Job Object 与崩溃恢复（`commander_cli.py`）

### 2.1 向后兼容侧表、迁移与哈希重放
不改动现有 `runs`、`queued_launches` 列结构，新增 `schema_migrations(version, applied_ts)` 与 5 张侧表：
1. `worktrees`：`worktree_id TEXT PRIMARY KEY`（`wt_<32hex>`）、`repo_key`、`repo_root`、`base_checkout_key`、`owner_channel`（`win`）、`worktree_path UNIQUE`、`git_common_dir`、`git_admin_dir`、`worktree_vol_serial`、`worktree_file_index`、`admin_vol_serial`、`admin_file_index`、`creation_generation`、`slug`、`base_branch_ref`、`branch_ref`、`created_base_oid`、`merged_source_oid`、`merged_result_oid`、`status`（`active|merged|removed|stale|orphaned`）、`caller_scope`、`create_request_id`、`revision`、`created_ts`、`updated_ts`；部分唯一索引 `(repo_key, branch_ref) WHERE status != 'removed'`；查询索引 `(repo_key, status, updated_ts)`；幂等唯一索引 `(caller_scope, create_request_id)`。
2. `worktree_routes`：`(caller_scope, request_id)` 联合主键、`repo_key`、`worktree_id`、`creation_generation`、`owner_channel`、`directive_hash`、`created_ts`。
3. `worktree_operations`：`operation_id TEXT PRIMARY KEY`、`worktree_id`、`repo_key`、`op_kind`（`create|merge|remove`）、`request_hash`、`target_generation`、`expected_revision`、`expected_base_ref`、`expected_base_oid`、`expected_source_ref`、`expected_source_oid`、`frozen_worktree_path`、`frozen_admin_dir`、`phase`（`preparing|landing|verifying|succeeded|failed|needs_recovery`）、`owner_pid`、`owner_ctime`、`result_json`、`created_ts`、`updated_ts`。
4. `worktree_runs`：`run_id PRIMARY KEY`、`worktree_id`、`creation_generation`、`worktree_path`、`created_ts`（保留历史行，占用结合 `runs.state` 与 `cleanup_state` 计算）。
5. `worktree_queue`：`queue_id PRIMARY KEY`、`worktree_id`、`creation_generation`、`worktree_path`、`created_ts`（队首转运行时在同一 `BEGIN IMMEDIATE` 事务内原子写入 `worktree_runs` 并终结队列项）。

- **兼容与哈希**：未迁移旧库只读 `worktree-list` 返回 `{"initialized": false, "items": []}`；未传 `--worktree-id` 时 v4 请求哈希 100% 保持原字段不变；传入 `--worktree-id` 时，将 `(worktree_id, creation_generation, frozen_worktree_path)` 显式纳入隔离启动请求哈希、`worktree_queue` 与回执。旧写入进程与队列等待器退出后方启用新门禁。

### 2.2 统一互斥矩阵与状态转换表
所有入口均在短 `BEGIN IMMEDIATE` 事务内校验冲突并原子认领，Git 在事务外执行：

| 操作类型 | 锁定粒度 | 并发与互斥规则 |
|---|---|---|
| `exec-launch --worktree-id`（所有模式含 `review`/`readonly`/`build`） | 真实 `checkout_key` | 同 checkout 严格 FIFO：若 `worktree_queue` 已有排队项，无 `--queue-on-lock` 的新请求直接返回 `workspace_busy`（exit 2，**绝不插队**）；同仓库**不同 checkout 真并发**；若 `repo_key` 存在运行中/待恢复 `worktree_operations`，拒绝。 |
| 传统无 `--worktree-id` 的 `--cwd`（含子目录解析至真实 checkout） | 真实 `checkout_key` | 保持既有 v4.5 `test_commander_v45_enhancements.py:191` 兼容语义，同时检查所属 `repo_key` 无运行中/待恢复 `worktree_operations`。 |
| `queued_launches` 队首认领 | 目标 `checkout_key` | 同一 `BEGIN IMMEDIATE` 内校验 `repo_key` 无生命周期操作且目标 `active`+身份匹配，原子转移 `worktree_queue → worktree_runs`。 |
| `pipeline_runner.py` 可写阶段（含 `shell`） | 真实 `checkout_key` | 启动前在同一 `BEGIN IMMEDIATE` 校验 `checkout_key` 及 `repo_key` 无冲突并登记占用，复用同等 Job Object 进程树退出核验。 |
| `worktree-create` / `worktree-merge` / `worktree-remove` | `repo_key` 生命周期独占 | 若该 `repo_key` 下**任意受管 checkout（含基准与所有 worktree）**存在活跃运行、未核验退出进程或排队任务，直接拒绝（`worktree_busy`，exit 2，不持锁等待）。 |
| `worktree-recover --operation-id <op>` | 认领既有 `operation_id` | 直接复用原操作持有的 `repo_key` 锁（不自等自身锁）。 |

- **状态转换**：`active → merged`（仅后验核验全部通过）；`active|merged → removed`（仅三项消失证明通过）；`active|merged → stale`（只读探测确认路径或登记缺失，超时记 `verification=unknown`）；`非 removed → orphaned`（双向 Git 链接/文件身份/`.wcc_generation` 不符，永久阻断变更与 `--force`）。

### 2.3 身份代次核验与 Windows 受管 Job Object
- **抗同路径重建**：受管根默认 `D:\CodexTasks\worktrees\<repo_slug>_<repo_hash8>\<worktree_id>`（支持环境变量 `WCC_WORKTREES_ROOT` 供测试隔离，解析 realpath 禁止 junction 越界）。创建前先持久化 `worktree_operations(op_kind='create', target_generation=G)`；创建后在 `git_admin_dir` 写入 `.wcc_generation`，并记录 checkout 与 `git_admin_dir` 的 Windows 原生文件身份（`GetFileInformationByHandle`：`dwVolumeSerialNumber` + `nFileIndexHigh/Low`）及双向 Git 链接；每次启动/合并/清理前全部复核。
- **Windows Job Object（覆盖全退出路径与流水线 `shell`）**：
  - 由真正存活至任务结束的 detached `exec-worker`（及 `pipeline_runner.py` 可写 `shell` 启动器）持有不可继承、禁用 breakaway、`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` 的 Job Object；
  - 通过 `ctypes` 封装 `CreateProcessW` + `STARTUPINFOEXW` + `UpdateProcThreadAttribute(PROC_THREAD_ATTRIBUTE_JOB_LIST)` 在创建瞬间原子入 Job，显式管理并关闭进程/线程/管道/Job 句柄；
  - **全部退出路径**（`exit 0`、**非零退出**、**启动后异常**、超时、取消）均须通过 `QueryInformationJobObject(JobObjectBasicAccountingInformation)` 核验 `ActiveProcesses == 0`（必要时终止残留后代并复核归零），方将 `cleanup_state` 置为 `verified` 并释放占用；监督进程异常退出无法核实时保持 `cleanup_state='failed'` 并持续阻断释放。

### 2.4 快照合并、安全清理、崩溃恢复与防 Push 边界
- **仓库边界拒绝**：非 Git（`not_a_git_repo`）、bare（`bare_repo_unsupported`）、unborn（`unborn_branch_unsupported`）、detached HEAD 无 `--base`（`detached_head_requires_base`）、gitlink `160000`（**覆盖创建时 `--base` 目标提交树 `git ls-tree -r <base_oid>`**、index 与待合并树 → `submodule_unsupported`）、进行中 Git 操作（`MERGE_HEAD`/`REBASE_HEAD`/`rebase-merge`/`rebase-apply`/`CHERRY_PICK_HEAD`/`REVERT_HEAD`/`sequencer`/`BISECT_LOG` → `git_operation_in_progress`）、浅历史无本地祖先证明（`shallow_history_insufficient`）；脏原目录创建返回 `source_repo_dirty: true`。
- **操作重放优先顺序**：`worktree-merge` 与 `worktree-remove` 均**先查 `(operation_id, request_hash)`**：若该 `operation_id` 已达终态（`succeeded`/`failed`）且 `request_hash` 一致，直接回放缓存结果（不重查实时快照）；若 `request_hash` 不同返回 `409`（exit 2）；仅新操作才进入实时快照与占用门禁。
- **冻结快照 `ff-only` 合并（`worktree-merge`）**：必传 8 项快照参数（`worktree_id`、`operation_id`、`expected_generation`、`expected_revision`、`expected_base_ref`、`expected_base_oid`、`expected_source_ref`、`expected_source_oid`），任一漂移返 `409`/exit 2；区分 `created_base_oid` 与 `expected_base_oid`；持久化 `phase='landing'` 后执行 `git merge --ff-only --no-overwrite-ignore <expected_source_oid>`；后验复核基准 checkout 真实身份、精确 `expected_base_ref`、`HEAD == expected_source_oid`、工作树/索引干净且无 `MERGE_HEAD`，方落账 `merged`、`revision += 1`。
- **安全清理（`worktree-remove`，保留分支）**：必传冻结快照参数；实时核验 `git merge-base --is-ancestor <current_source_oid> <base_branch_ref>`、staged/unstaged/untracked/ignored 文件与 Git `locked` 状态（`--force` 仅限本地 CLI 且仅放宽已验证无占用目标的脏/未合并检查）；持久化 `phase='landing'` 后仅执行定向 `git worktree remove [--force] <worktree_path>`（禁全局 `prune`）；后验分别证实：(1) `worktree_path` 消失、(2) porcelain 条目消失、(3) 冻结 `git_admin_dir` 消失，方落账 `removed`、`revision += 1`。
- **三处崩溃恢复（`worktree-recover --operation-id <op>` 或同 `operation_id` 重试）**：
  1. **Git 写入前崩溃**（`phase='preparing'`，或 `merge` 已写 `phase='landing'` 但 Git 尚未改动且 `HEAD == expected_base_oid`、工作树/索引干净无 `MERGE_HEAD`）：标记 `failed` 并释放 `repo_key` 锁；
  2. **Git 已成功但 SQLite 未提交**（`phase='landing'`）：合并场景必须复核基准 checkout 真实身份、精确 `expected_base_ref`、`HEAD == expected_source_oid`、工作树/索引干净且无 `MERGE_HEAD` 后补账 `merged` 并解锁；清理场景复核三项消失证明后补账 `removed` 并解锁；其他异常状态维持 `needs_recovery`；
  3. **目录与登记半清理恢复**：若 checkout 或 `git_admin_dir` 一端已消失，**独立核验仍存活的那一端**：`git_admin_dir` 存活时核验其 `.wcc_generation` 与冻结文件身份（`admin_vol_serial`/`admin_file_index`）；checkout 存活时核验其冻结文件身份（`worktree_vol_serial`/`worktree_file_index`）及 `.git` 指向 `frozen_admin_dir`；验证通过后方可定向重试清理，直至三项消失证明成立（绝不调全局 `prune`）。
- **分层防 Push 与 Git 包装器**：
  - **Layer 1（Commander 生命周期 Git 调用）**：固定 argv、清空继承 `GIT_*`、显式 `--no-ext-diff --no-textconv`、空只读 `core.hooksPath`、`GIT_ALLOW_PROTOCOL=`（空传输允许列表），并拒绝有效配置中含 `merge.<driver>.driver`、`filter.<driver>.clean`、`filter.<driver>.smudge`、**`filter.<driver>.process`** 或 `extensions.partialClone` 的仓库。
  - **Layer 2（Worker 子进程防误操作护栏）**：按用户本机 `dev_full` 研发授权，隔离 worktree worker 注入 `GIT_ALLOW_PROTOCOL=` + `GIT_TERMINAL_PROMPT=0` + `GIT_SSH_COMMAND=false` 作为防误操作护栏（经行为探针验证不影响本地 `status`/`commit`/`diff`/`worktree` 且阻断意外 `git push`）；显式要求 OS/网络级强制防外联时通过 `--strict-push-sandbox` 返回 Phase 2 拒绝（exit 2）。
- **CLI 输出与退出码**：stdout 单 JSON；`0` = 成功/已受理/幂等回放，`2` = 参数/门禁拒绝/快照冲突，`1` = 基础设施故障/`needs_recovery`。

---

## 三、审计面板 API、严格 CSP 与开箱即用安全（`runs_viewer.py`）

- **全路由 Host 与分路由鉴权**：
  - 统一给 `/api/runs`、`/api/run`、`/api/worktrees`、`/api/worktree-diff`、`/api/worktree-ops` 强制校验 canonical `Host == 127.0.0.1:<server.server_port>`。
  - `GET /api/worktrees?view=picker&status=active`（支持 `limit`/`offset` 分页与按 `id=<wt_id>` 单查）：直读 SQLite 返回最小字段（无绝对路径、无 run ID、无匿名 `req` 查询）；`WCC_EXTENSION_ORIGIN` 缺省或无效时省略 CORS 头（MV3 后台凭已有 loopback `host_permissions` 开箱即用），配置有效时仅对精确扩展源返回 `GET, OPTIONS` CORS。
  - `GET /api/worktrees?view=full`（或 `status=all`）：必须校验 Viewer `X-WCC-Cancel-Token`、无 CORS；按仓库合并 Git 探测（并发 ≤ 4），强制注入 `GIT_OPTIONAL_LOCKS=0`（`--no-optional-locks`），并受整请求时限、stdout/stderr 字节上限与超时子进程强制回收约束（超时返回 `verification="unknown"`、`dirty_files=null`、`observed_ts`）。
  - `GET /api/worktree-diff?id=<wt_id>`：canonical Host + Viewer token + 无 CORS + 拒绝显式异源；冻结 `(base_oid, head_oid)`，10s 整请求预算约束等待、stdout（128 KiB UTF-8 流式截断）、stderr（16 KiB）与子进程回收；二进制仅返路径与摘要，附 `uncommitted_file_count`。
  - `GET /api/worktree-ops?operation_id=<op>`：canonical Host + Viewer `X-WCC-Cancel-Token` + 无 CORS + 拒绝显式异源。
  - `POST /api/worktree-merge` / `POST /api/worktree-remove`：复用 `post_cancel()` 鉴权，必传完整冻结快照参数，Web 清理禁用 `--force`；仅在操作已持久化至 `worktree_operations` 后方可返回 `202 Accepted`。
- **完整外部化静态资源与严格 CSP**：将 `runs_viewer.py` 所有内联 `<script>`、`<style>` 及元素内联 `style=` 全部迁至 `/static/app.js` 与 `/static/app.css`（`Cache-Control: no-store`）；token 仅经 canonical HTML `<meta name="wcc-csrf-token">` 下发；所有共用 HTML 路由启用 `default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'`。Worktrees 抽屉全量 `createElement` + `textContent` 渲染；审计列表与轮次编号按 `(worktree_id, chain_id)` 隔离展示并支持按 ID 深链。

---

## 四、可复跑验收与回归隔离矩阵

1. **全套回归彻底隔离**：所有测试套件（`test_hardening_v3.py` 独立 `main()`、`test_hardening_v4.py`、`test_commander_v45_enhancements.py`、`test_worktree_v46.py`）必须在临时目录副本中运行，显式隔离临时 Git 仓库、临时 SQLite、临时 `runs/` 与 `captures/`、临时受管 worktree 根（`WCC_WORKTREES_ROOT`）、`WCC_DISABLE_AUTO_VIEWER=1`（子进程继承）、`WCC_TEST_WORKER_CMD` 与动态端口 `127.0.0.1:0`，严禁触碰生产 `ROOT/runs` 与 `18765`。
2. **同步升级既有测试与插件**：`manifest.json` 升至 `1.0.17`（含 `"webNavigation"`），同步更新 `test_hardening_v3.py` 与 `test_commander_v45_enhancements.py` 的版本、权限、外置脚本、严格 CSP 与 CORS 断言；`node --check` 校验 `background.js`、`content.js`。
3. **新增 `tests/test_worktree_v46.py` 与 Node 扩展测试**：覆盖路由全表（含 `--caller-scope` 精确校验与旧入口降级阻断）、Phase 2 硬拒绝、同 checkout FIFO vs 同仓库双 worktree 真并发、流水线冲突与 Job Object 全路径（含非零退出/异常/残留后代阻断）、抗同路径重建、gitlink `--base` 树检查、快照 `409`、重放优先顺序、三处崩溃恢复（含半清理独立身份核验）、`GIT_ALLOW_PROTOCOL=` + `filter.*.process` 拦截、全路由鉴权与探测预算、真实无头浏览器（Edge/Chromium）CSP 与渲染验收。
4. **上线前人工实测**：真机 Gem 端到端核对首发、复用、拒绝分支的实际运行回执与 checkout 路径。
