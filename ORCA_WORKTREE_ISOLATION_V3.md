# Web Codex Commander 隔离工作区（Git Worktree）功能设计方案 · V3 收口定稿草案（v4.6）

> **编制日期**：2026-12-10（整合 R1 `b3c59888` 与 R2 `6bc20668` 全部评审结论，收敛首发范围以确保高确定性施工与全量验收）  
> **目标仓库**：`D:\CodexTasks\web-codex-commander`（基于 v4.5 底座：`commander_cli.py`、`runs_viewer.py`、`pipeline_runner.py`、`chrome-extension/` 1.0.16）

---

## 0. 首发范围收敛与三条硬不变量

### 0.1 v4.6 首发交付范围（Phase 1）与 Phase 2 门禁
为消除高风险半成功恢复分支、确保 `gpt-6.2-sol / medium` 一次高质量完工并全绿通过测试，v4.6 首发严格收敛为：
- **纳入首发（Phase 1）**：
  1. **Windows 原生受管 Worktree**（含 `D:\...` 及其 `/mnt/<drive>/...` 别名统一路由至 Windows 原生 `git.exe` 与 Windows 受管根）；
  2. **合回基准分支**：仅开放 `ff-only`（零暂存目录、`--ff-only --no-overwrite-ignore`、绑定冻结 OID 快照）；
  3. **清理工作区**：仅安全移除 checkout 并保留分支（不删分支、不调全局 `git worktree prune`）；
  4. **Chrome 扩展按对话 ID 独立记忆 + 显式选择复用**（支持同标签页左侧边栏多对话切换与多标签页并发，取消易受旧 DOM 残留干扰的“首发自动猜测迁绑”）；
  5. **Viewer 严格 CSP（外置 `/static/app.js` 与 `/static/app.css`）、分路由鉴权与 Worktrees 抽屉**。
- **明确延后至 Phase 2（首发硬拒绝，绝不静默降级）**：
  - WSL 原生 Linux 仓库 worktree（待逐任务 cgroup v2 `populated=0` 核验就绪）→ 返回 `error.code="wsl_worktree_not_enabled_v46"`（exit 2）；
  - `merge` / `squash` 非快进合并 → 返回 `error.code="unsupported_merge_mode_v46"`（exit 2）；
  - `--delete-branch` 自动删分支 → 返回 `error.code="delete_branch_not_enabled_v46"`（exit 2）；
  - `--strict-push-sandbox`（OS/网络级强制防外联后端）→ 返回 `error.code="strict_push_sandbox_unavailable"`（exit 2）。

### 0.2 三条可执行硬不变量
1. **隔离不可静默降级**：任何携带 `wt=` 或保留前缀 `req=wcc_wt_...` 的派单，必须经确定性路由表 `(caller_scope, req) → (repo_key, worktree_id, generation, owner_channel)` 精确绑定，且仅允许进入该已验证、活跃的受管 worktree；禁止回退原目录或串用其他 worktree。
2. **统一占用与归属核验**：所有入口（直接派单、旧 `--cwd` 别名、队首认领、流水线可写阶段、创建/合并/清理）共享同一 SQLite 事务互斥矩阵；任何存在占用、受管进程树未确认归零、或路径/双向 Git 链接/文件身份/`.wcc_generation` 代次不符的 worktree 禁止变更（`--force` 亦不可绕过）。
3. **后验状态落账**：任何 `merged`、`removed` 或恢复成功回执，必须由操作完成后的真实 Git 后验状态与冻结快照核验支撑；崩溃或未知状态保持 `needs_recovery` / `verification=unknown` 并保留锁。

---

## 一、Chrome 扩展（`1.0.17`）与确定性路由契约

### 1.1 右侧面板控件、SPA 切对话与后台串行存储
- **对话命名空间**：`/app/<id>` → `conv:app:<id>`；`/gem/<gem_id>/<id>` → `conv:gem:<gem_id>:<id>`；无 ID 的空白新建页 → 文档内临时键 `draft:<documentDraftNonce>`（绝不跨对话或跨标签页共享）。
- **SPA 路由监听**：`manifest.json` 升至 `1.0.17` 并新增 `"webNavigation"` 权限；`background.js` 监听顶层帧（`frameId === 0`）的 `chrome.webNavigation.onHistoryStateUpdated` 并通知 `content.js`；`content.js` 在 `visibilitychange`、`focus` 与点击发送前同步复核 `location.pathname` 与单调 `navSeq`。用户在**同一标签页左侧边栏**切换多个对话时，右侧面板实时切回对应对话 ID 的绑定状态。
- **串行化 `wccConvWorktrees` 存储**：所有读写、版本 CAS 与 **LRU(200)** 淘汰均在 `background.js` 串行队列内完成提交后再应答；后台重启或条目被 LRU 淘汰后，旧版本号 CAS 写入直接拒绝。若历史对话绑定被淘汰或读取失败，面板显示**“绑定未恢复”**，在用户显式重选目标前阻断带 `wt` 提交（保持草稿不静默回退原目录）。
- **取消首发自动迁绑（闭合 P0-2）**：新建空白页使用 `wt=new[:<slug>]` 发送并创建工作区后，**不做基于 DOM 猜测的自动迁移**；待创建完成后，用户在目标对话（已有 `/app/<id>`）的下拉列表中显式选择该新建 `worktree_id` 即完成该对话的持久化绑定，后续轮次自动复用。失败回滚回调仅在 `(navSeq, draftNonce)` 未变化且编辑器内容仍等于本次注入文本时恢复。
- **选择器刷新与降级**：下拉列表调用 `background.js` 访问 `GET /api/worktrees?view=picker&status=active`，区分 `404`（旧 Viewer）、离线、空列表、所选项已失效（保留置灰项并支持跨页按 ID 单查回显）；请求去重并按单调序号丢弃乱序响应；控件置于现有滚动区、`styles.css` 窄窗限宽、状态提示带 `aria-live="polite"`。

### 1.2 路由胶囊与确定性入口 `worktree-route`（闭合 P0-1）
- **胶囊语法**：首行完整匹配（允许前置现有 MCP 行）；原目录模式保持原有 `req=wcc_<ts>_<rand>` 与无 `wt` 格式。隔离模式**必须成对出现**保留前缀 `req=wcc_wt_<ts36>_<rand>` 与唯一 `wt` 字段（`wt=new`、`wt=new:<slug>` `[A-Za-z0-9_-]{1,32}`、或 `wt=wt_[0-9a-f]{32}`）；拒绝重复、空值、跨行、超长或仅带其一。
- **唯一路由入口 `commander_cli.py worktree-route`**：
  - 入参：`--directive-header <raw_line>`、`--repo <authorized_repo_dir>`、`--caller-scope <web_skill|desktop_skill|local_cli>`（由受控入口固定传入）、可选 `--base <local_branch>`（detached HEAD 时必传）。
  - 行为：按本地授权仓库配置校验 `--repo`；解析 `wt`、`channel`、`req`；`manual_mcp` + `wt` 硬拒绝（`incompatible_channel_for_worktree`，exit 2）；校验后在 `worktree_routes` 持久化 `(caller_scope, request_id) → (repo_key, worktree_id, creation_generation, owner_channel, directive_hash)`。
- **一条胶囊对应一次派单的确定性行为表**：

| 场景 | 入参 | 确定性行为与回执 |
|---|---|---|
| 首发创建 | `req=wcc_wt_A`, `wt=new[:slug]`, `--repo R` | 创建工作区 `W`（生成代次 `G`），持久化路由 `A → (R, W, G, win)`；`exec-launch --request-id wcc_wt_A --worktree-id W` 核验匹配后在 `W` 启动。 |
| 同一隔离区第 2/3 轮 | 新 `req=wcc_wt_B`, `wt=W`, `--repo R` | 核验 `W` 属于 `R`、状态 `active`、身份与代次匹配；持久化 `B → (R, W, G, win)`；每轮独立运行回执，复用同一 `W`。 |
| 同请求幂等重试 | 重复 `req=wcc_wt_A` + 完全相同参数 | 先比对 `directive_hash`，一致则直接回放原路由/运行回执（不重查新建条件）。 |
| 同请求篡改参数 | 重复 `req=wcc_wt_A` + 不同 `wt`/`repo`/`channel` | 返回 `error.code="request_id_conflict"`（exit 2）。 |
| 错 ID / 非 `active` / 身份不符 | `req=wcc_wt_C`, `wt=W_bad` | 返回 `worktree_not_active` 或 `worktree_identity_mismatch`（exit 2），禁止启动。 |
| 旧 Skill / 漏传 `--worktree-id` | `exec-launch --request-id wcc_wt_A` 无 `--worktree-id`，或同时传 `--cwd` | 硬拒绝（`worktree_required_for_wt_request` / `mutually_exclusive_cwd_and_worktree`，exit 2）。 |
| 旧入口切换屏障 | 旧 Skill 与旧 CLI 仍混跑窗口 | 扩展与 Skill 同步切换前关闭隔离开关；上线前须以真实 Gem 验收首发、复用与拒绝分支的实际回执与 checkout 路径。 |

---

## 二、SQLite 侧表、互斥矩阵、进程树核验与防 Push 边界（`commander_cli.py`）

### 2.1 向后兼容侧表与迁移（闭合 P1-4）
不修改现有 `runs`、`queued_launches` 列结构，新增 `schema_migrations(version, applied_ts)` 与 5 张侧表：
1. `worktrees`：`worktree_id TEXT PRIMARY KEY`（`wt_<32hex>`）、`repo_key`、`repo_root`、`base_checkout_key`、`owner_channel`（`win`）、`worktree_path UNIQUE`、`git_common_dir`、`git_admin_dir`、`worktree_vol_serial`、`worktree_file_index`、`admin_vol_serial`、`admin_file_index`、`creation_generation`、`slug`、`base_branch_ref`、`branch_ref`、`created_base_oid`、`merged_source_oid`、`merged_result_oid`、`status`（`active|merged|removed|stale|orphaned`）、`caller_scope`、`create_request_id`、`revision`、`created_ts`、`updated_ts`；部分唯一索引 `(repo_key, branch_ref) WHERE status != 'removed'`；查询索引 `(repo_key, status, updated_ts)`；创建幂等唯一索引 `(caller_scope, create_request_id)`。
2. `worktree_routes`：`(caller_scope, request_id)` 联合主键、`repo_key`、`worktree_id`、`creation_generation`、`owner_channel`、`directive_hash`、`created_ts`。
3. `worktree_operations`：`operation_id TEXT PRIMARY KEY`、`worktree_id`、`repo_key`、`op_kind`（`create|merge|remove`）、`request_hash`、`target_generation`、`expected_revision`、`expected_base_ref`、`expected_base_oid`、`expected_source_ref`、`expected_source_oid`、`frozen_worktree_path`、`frozen_admin_dir`、`phase`（`preparing|landing|verifying|succeeded|failed|needs_recovery`）、`owner_pid`、`owner_ctime`、`result_json`、`created_ts`、`updated_ts`。
4. `worktree_runs`：`run_id PRIMARY KEY`、`worktree_id`、`creation_generation`、`worktree_path`、`created_ts`（历史关联行保留，活跃占用结合 `runs.state` 与 `cleanup_state` 计算）。
5. `worktree_queue`：`queue_id PRIMARY KEY`、`worktree_id`、`creation_generation`、`worktree_path`、`created_ts`（队首认领转运行时在同一 `BEGIN IMMEDIATE` 事务内原子写入 `worktree_runs` 并删除/终结队列项）。

未迁移旧库执行只读 `worktree-list` 返回 `{"initialized": false, "items": []}`；未传 `--worktree-id` 时 v4 哈希计算 100% 保持原字段不变。旧版本写入进程与队列等待器全部退出后，方启用 v4.6 新门禁。

### 2.2 统一互斥矩阵与状态转换表（闭合 P0-3）
所有受管入口（直接 `exec-launch` 含 `review`/`readonly`/`build`、旧 `--cwd` 别名含子目录解析至真实 checkout、队首认领、`pipeline_runner.py` 可写阶段、`worktree-create/merge/remove`）均在短 `BEGIN IMMEDIATE` 事务内检查冲突并原子认领，Git 执行在事务外进行：

| 操作类型 | 锁定粒度 | 并发与互斥规则 |
|---|---|---|
| `exec-launch`（所有模式，含 `review`/`readonly`/`build`）与旧 `--cwd` 别名 | 真实 `checkout_key`（经原生 Git 解析至顶层 checkout） | 同 `checkout_key` 串行（`--queue-on-lock` 走 FIFO，不带则按现有锁冲突语义返回）；同仓库**不同 checkout 真并发**；若 `repo_key` 存在运行中/待恢复 `worktree_operations`，一律拒绝。 |
| `queued_launches` 队首认领 | 目标 `checkout_key` | 同一 `BEGIN IMMEDIATE` 内校验无 `repo_key` 生命周期锁且目标仍为 `active`+身份匹配，原子转移 `worktree_queue → worktree_runs`。 |
| `pipeline_runner.py` 可写阶段（含 `shell`） | 真实 `checkout_key` | 启动前在 `BEGIN IMMEDIATE` 内校验目标 `checkout_key` 及所属 `repo_key` 无生命周期操作并登记占用。 |
| `worktree-create` / `worktree-merge` / `worktree-remove` | `repo_key` 生命周期独占（基于真实 `git_common_dir`） | 若目标或基准 checkout 存在任何活跃运行、未核验退出进程或**排队任务**，直接拒绝（`worktree_busy`，exit 2，不持锁等待队列）；覆盖基准 checkout 及同仓库所有受管写入。 |
| `worktree-recover --operation-id <op>` | 认领既有 `operation_id` | 直接复用原操作持有的 `repo_key` 锁（不自等自身锁），凭 Git 实时证据完成补账或维持 `needs_recovery`。 |

- **外部非受管 Git 写入声明**：若用户在 Commander 之外直接对基准 checkout 执行外部 Git 写入，自动合并的独占前提为“基准目录在落地窗口内无外部并发修改”；落地前后通过冻结 `base_oid` 与 `base_branch_ref` 核验捕获外部变更并安全中止。

**Worktree 状态转换表**：
- `active → merged`：仅当 `worktree-merge` 后验核实基准 checkout 真实身份、精确 `base_branch_ref`、`HEAD == expected_source_oid`、工作树/索引干净无 `MERGE_HEAD` 后提交，`revision += 1`。
- `active | merged → removed`：仅当 `worktree-remove` 核验无占用、身份一致、实时祖先证明通过（或合法 `--force`）且后验确认目录、porcelain 条目与冻结 `git_admin_dir` 全部消失后提交，`revision += 1`。
- `active | merged → stale`：只读探测确认原路径或 Git 登记已缺失（注：探测超时记 `verification=unknown`，不改 `stale`）。
- `任意非 removed → orphaned`：核验发现双向 Git 链接、原生文件身份或 `.wcc_generation` 标记不匹配（永久阻断自动变更与 `--force`）。

### 2.3 身份代次核验与 Windows 受管 Job Object（闭合 P0-4）
- **抗同路径重建的身份核验**：
  - 受管根为 `D:\CodexTasks\worktrees\<repo_slug>_<repo_hash8>\<worktree_id>`（解析真实路径，禁止 junction 越界）；
  - `worktree-create` 在 Git 创建前先写入 `worktree_operations(op_kind='create', target_generation=G)`；创建成功后立即在 `git_admin_dir` 下写入 `.wcc_generation`（记录 `worktree_id` + `creation_generation`），并采集 checkout 与 `git_admin_dir` 的 Windows 原生文件身份（`GetFileInformationByHandle` 的 `dwVolumeSerialNumber` + `nFileIndexHigh/Low`）及双向 Git 链接（checkout `.git` 指向 `git_admin_dir`，`git_admin_dir/gitdir` 指回 checkout `.git`）落库；
  - 每次 `exec-launch --worktree-id`、合并或清理前必须全部复核通过；标记缺失、文件身份替换或核验超时均阻断。
- **Windows Job Object 受管进程树（单一确定性实现路径）**：
  - Job Object 句柄由真正存活至任务结束的 detached `exec-worker` 监督进程创建并全程持有（绝不由短命 `exec-launch` 持有），属性设为不可继承、`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` 且禁用 `JOB_OBJECT_LIMIT_BREAKAWAY_OK` / `SILENT_BREAKAWAY_OK`；
  - 子进程通过 `ctypes` 封装的 Windows 原生 `CreateProcessW` + `STARTUPINFOEXW` + `UpdateProcThreadAttribute(PROC_THREAD_ATTRIBUTE_JOB_LIST)` 在**创建瞬间原子加入 Job**（消除 `Popen` 后入 Job 的抢跑窗口，且显式关闭进程/主线程/管道/Job 句柄）；
  - 正常退出（exit 0）、超时与取消三条路径均由 `exec-worker` 查询 `QueryInformationJobObject(JobObjectBasicAccountingInformation)` 确认 `ActiveProcesses == 0`（必要时终止残留后代并复核归零）后，方将 `cleanup_state` 置为 `verified` 并释放 worktree 占用；若监督进程异常退出且无法核实进程树清空，保持 `cleanup_state='failed'` 并持续阻断释放。

### 2.4 快照绑定合并、安全清理、崩溃恢复与防 Push 边界（闭合 P0-5、P0-6、P0-7、P1-3）
- **仓库边界拒绝规则（P1-3）**：非 Git（`not_a_git_repo`）、bare（`bare_repo_unsupported`）、unborn 无提交（`unborn_branch_unsupported`）、detached HEAD 且无 `--base`（`detached_head_requires_base`）、涉及 gitlink `160000`（检查 index 与待合并树 → `submodule_unsupported`）、存在进行中 Git 操作（检查 `MERGE_HEAD`/`REBASE_HEAD`/`rebase-merge`/`rebase-apply`/`CHERRY_PICK_HEAD`/`REVERT_HEAD`/`sequencer`/`BISECT_LOG` → `git_operation_in_progress`）、浅克隆缺少本地祖先证明（`shallow_history_insufficient`）；脏原目录创建返回 `source_repo_dirty: true` 告警。
- **冻结快照 `ff-only` 合并（`worktree-merge`）**：
  - 必传 `--worktree-id`、`--operation-id`、`--expected-generation`、`--expected-revision`、`--expected-base-ref`、`--expected-base-oid`、`--expected-source-ref`、`--expected-source-oid`（CLI 与 POST 统一，任一漂移返回 `409` / exit 2）；
  - 区分 `created_base_oid`（创建基准）与 `expected_base_oid`（本次预览基准）；校验基准 checkout 真实身份、处于精确 `expected_base_ref`、staged/unstaged/untracked 干净、源 worktree 干净且 `git merge-base --is-ancestor <expected_base_oid> <expected_source_oid>` 成立；
  - 持久化 `phase='landing'` 后执行 `git merge --ff-only --no-overwrite-ignore <expected_source_oid>`；后验核查基准 checkout 真实身份、精确 `expected_base_ref`、`HEAD == expected_source_oid`、索引与工作树干净无 `MERGE_HEAD` 后，提交 `status='merged'`、`merged_source_oid`、`merged_result_oid`、`revision += 1`。
- **安全清理（`worktree-remove`，保留分支）**：
  - 必传冻结快照参数；预检冻结 `worktree_path`、`git_admin_dir`、`branch_ref`、`current_source_oid`；以实时 `git merge-base --is-ancestor <current_source_oid> <base_branch_ref>` 证明已合入（不信历史 `status='merged'`），检查 staged/unstaged/untracked/ignored 文件与 Git worktree `locked` 状态；`--force`（仅本地 CLI）只放宽已验证归属且无占用目标的脏/未合并检查；
  - 持久化 `phase='landing'` 后仅执行定向 `git worktree remove [--force] <worktree_path>`（**严禁调用全局 `git worktree prune`**）；后验分别证实：(1) `worktree_path` 目录消失、(2) `git worktree list --porcelain` 中该 checkout 条目消失、(3) 已冻结的 `git_admin_dir` 物理目录消失，方标记 `status='removed'`、`revision += 1`。
- **三处崩溃恢复契约（`worktree-recover --operation-id <op>` 或同 `operation_id` 重试）**：
  1. **Git 写入前崩溃**（`phase='preparing'`）：验证基准/目标均未改动，标记 `failed` 并释放 `repo_key` 锁；
  2. **Git 已成功但 SQLite 未提交**（`phase='landing'`）：合并场景核验基准处于精确 `expected_base_ref`、`HEAD == expected_source_oid` 且工作树/索引干净后补账 `merged` 并释放锁；清理场景核验三项消失证明后补账 `removed` 并释放锁；
  3. **目录与登记只清掉一半**（例如目录已删但 `git_admin_dir` 仍残留，或 Windows 文件锁阻断删除）：保持 `phase='needs_recovery'` 与 `repo_key` 锁，允许同 `operation_id` 安全重试定向清理（绝不调全局 `prune`），直至三项证明全部成立或人工介入。
- **诚实分层的防 Push 与 Git 包装器（闭合 P0-7）**：
  - **Layer 1（Commander 生命周期 Git 调用）**：固定 argv、清空全部继承 `GIT_*` 环境变量、显式传递 `--no-ext-diff --no-textconv`、空只读 `core.hooksPath`、`GIT_ALLOW_PROTOCOL=`（空传输允许列表，直接阻断所有远程协议），并预先解析有效配置拒绝含外部 `merge.<driver>.driver`、`filter.<driver>.clean|smudge` 或 `extensions.partialClone` 的仓库。
  - **Layer 2（隔离 Worker 子进程防误操作护栏）**：启动隔离 worktree worker 时，在子进程环境注入 `GIT_ALLOW_PROTOCOL=` + `GIT_TERMINAL_PROMPT=0` + `GIT_SSH_COMMAND=false`（经行为探针验证不影响本地 `status`/`commit`/`diff`/`worktree`，且拦截意外 `git push`）。文档与回执明确标注：在当前 `dev_full` 全权限模式下此层属于**防误操作护栏**；需要 OS/网络级强制防外联时通过 `--strict-push-sandbox` 触发 Phase 2 门禁拒绝。
- **CLI 输出与退出码**：stdout 单 JSON；`0` = 成功/已受理/幂等回放，`2` = 参数/门禁拒绝/快照冲突，`1` = 基础设施故障/`needs_recovery`。

---

## 三、审计面板 API、严格 CSP 与开箱即用安全（`runs_viewer.py`）

- **分路由鉴权与开箱即用（闭合 P1-5）**：
  - 统一给 `/api/runs`、`/api/run`、`/api/worktrees`、`/api/worktree-diff`、`/api/worktree-ops` 补齐 canonical `Host == 127.0.0.1:<server.server_port>` 校验。
  - **`GET /api/worktrees`**：
    - `view=picker`（默认，`status=active`，支持分页 `limit`/`offset` 与按 `id=<wt_id>` 单查以支持跨页选中回显）：直接读取 SQLite 登记（不触发全表 Git 探测），仅返回最小选择字段（无绝对路径、无 run ID、无匿名 `req` 查询）。`WCC_EXTENSION_ORIGIN` 缺省或无效时**省略 CORS 头**（MV3 `background.js` 凭借既有 loopback `host_permissions` 开箱即用）；配置有效时仅对精确扩展源返回 `GET, OPTIONS` CORS。
    - `view=full` 或 `status=all`：必须校验 Viewer `X-WCC-Cancel-Token`，无 CORS；按仓库合并 Git 探测，并发 ≤ 4，受整请求时间预算约束，超时返回 `verification="unknown"`、`dirty_files=null`、`observed_ts`。
  - **`GET /api/worktree-diff?id=<wt_id>`**：canonical Host + Viewer token + 无 CORS + 拒绝显式异源；固定 `(base_oid, head_oid)`，整请求预算（10s）同时约束等待、stdout（128 KiB UTF-8 流式截断）、stderr（16 KiB 上限）与子进程强制回收；二进制仅返回路径与摘要，另附 `uncommitted_file_count`。
  - **`POST /api/worktree-merge` / `POST /api/worktree-remove`**：复用 `post_cancel()` 统一鉴权（动态 canonical Host/Origin、无 CORS、常量时间 token、`application/json` ≤ 4 KiB），必传完整冻结快照参数（`id`、`operation_id`、`expected_generation`、`expected_revision`、`expected_base_ref`、`expected_base_oid`、`expected_source_ref`、`expected_source_oid`），Web 清理禁止 `--force`；仅在操作已持久化登记至 `worktree_operations` 后方可返回 `202 Accepted`（配 `GET /api/worktree-ops?operation_id=<op>` 轮询）。
- **完整外部化静态资源与严格 CSP（闭合 P1-7、P2-2）**：
  - 将 `runs_viewer.py` 所有内联 `<script>`、内联 `<style>` 及 HTML 元素内联 `style="..."` 全部迁移至同源 `/static/app.js` 与 `/static/app.css`（`Cache-Control: no-store`）；token 仅经 canonical HTML `<meta name="wcc-csrf-token">` 下发。
  - 所有共用 HTML 路由启用严格 CSP：`default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'`。
  - Worktrees 抽屉全部使用 `createElement` + `textContent` 渲染，确认弹窗冻结完整快照；审计列表与轮次编号同步按 `(worktree_id, chain_id)` 隔离展示并在 run/queue 卡片展示归属 `worktree_id`/仓库/通道，支持按 ID 深链。

---

## 四、可复跑验收与回归隔离（闭合 P1-8）

1. **测试环境彻底隔离**：
   - 新增环境变量 `WCC_DISABLE_AUTO_VIEWER=1`（由所有子进程继承），测试副本默认开启，彻底杜绝测试触碰生产 `127.0.0.1:18765` 或 `ROOT/runs`；
   - 新增显式测试替身入口环境变量 `WCC_TEST_WORKER_CMD`，替代源码字符串替换以兼容 Windows Job Object 启动重构；
   - 同步更新 `manifest.json`（`1.0.17` + `"webNavigation"`）、`tests/test_hardening_v3.py`（独立 `main()` 在临时副本运行）与 `tests/test_commander_v45_enhancements.py`（版本号、权限、外部脚本、严格 CSP 与 CORS 断言）。
2. **新增 `tests/test_worktree_v46.py` 与 Node 扩展测试**：
   - **路由与扩展**：首发/第 2–3 轮复用/幂等重放/篡改冲突/错 ID/旧 Skill 漏传 `--worktree-id`/`manual_mcp`+`wt`/WSL 与 `merge`/`squash`/`--delete-branch` Phase 2 拒绝；双标签并发、CAS 冲突、LRU 第 201 条、后台重启、单标签页 SPA 切对话、“绑定未恢复”阻断、跨页选中回显、扩展换目录无 `WCC_EXTENSION_ORIGIN` 开箱即用。
   - **互斥、Job 与身份**：同 checkout FIFO vs 同仓库双 worktree 真并发、旧 `--cwd` 别名、队首原子转移、流水线冲突；父进程退出后仍有后代进程时 Job Object 核验阻断释放；同路径删除重建后 `.wcc_generation`/文件身份不匹配阻断（含 `--force`）。
   - **快照、恢复与防 Push**：预览后新增提交或基准切分支返回 `409`；三处故障注入（Git 写入前、Git 成功后 SQLite 未提交、目录与登记半清理）及其恢复验证；本地 bare remote 夹具验证 `GIT_ALLOW_PROTOCOL=` 拦截意外 `git push` 且不伤本地 `commit`/`diff`/`worktree`。
   - **HTTP 与真实 CSP**：全部 `127.0.0.1:0`，验证旧 `/api/runs` 与新路由的 Host/Origin/token/CORS/diff 整预算/stderr 截断/`202` 持久登记与真实无头浏览器（或严格静态+DOM 验证）无 CSP 违规与无 XSS 注入。
   - **上线前实测**：真机 Gem 端到端验收首发、复用、拒绝三分支的实际回执与 checkout 路径。
