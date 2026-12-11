# Web Codex Commander 隔离工作区（Git Worktree）功能设计方案 · V2 修订稿（v4.6）

> **编制日期**：2026-12-10（基于 R1 独立评审 `20261211_101231_b3c59888_worktree_v46_review_r1` 逐项修订，解决全部 7 项 P0、8 项 P1 与 2 项 P2）  
> **目标仓库**：`D:\CodexTasks\web-codex-commander`（基于 v4.5 底座：`commander_cli.py`、`runs_viewer.py`、`pipeline_runner.py`、`chrome-extension/` 1.0.16）

---

## 0. 三条可执行不变量（Hard Invariants）

1. **隔离不可静默降级（No Silent Downgrade）**：任何携带 `wt=` 或保留工作区请求前缀 `req=wcc_wt_...` 的派单，**只能**落入经过身份与活跃性核验的受管 worktree；缺少已验证 worktree 目标、或通道不兼容（如 `manual_mcp`）时一律硬拒绝，绝不回退到原仓库目录。
2. **统一占用与归属核验（Unified Lease & Provenance）**：任何 worktree 在存在在途任务（含 `review`/`readonly`/`build`）、排队任务、可写流水线阶段、未核验退出的受管进程树，或仓库/管理目录身份与创建代次不匹配时，**禁止**执行合并或清理（`--force` 亦不可绕过占用与身份不符）。
3. **后验状态落账（Post-Condition Grounding）**：任何 `merged` 或 `removed` 成功回执，必须由操作完成后的真实 Git 后验状态（HEAD、索引、工作树、OID 祖先关系、路径与 Git 登记消失）支撑；超时或未知状态返回 `needs_recovery` / `verification=unknown` 并保留占用锁。

---

## 一、核心交互、按对话独立记忆与防降级路由（Chrome 扩展 `1.0.17`）

### 1.1 右侧面板「工作区模式（Git Worktree）」控件
- 放入现有可滚动面板区域（`styles.css` 窄窗限宽），异步状态更新使用 `aria-live="polite"`。
- **默认模式**：`原目录（默认）`（不附带 `wt=`，使用原有 `req=wcc_<ts>_<rand>`，100% 向后兼容）。
- **隔离模式**：`隔离工作区（Git Worktree）`
  - **新建工作区**：可选 `slug`（严格匹配 `[A-Za-z0-9_-]{1,32}`，留空时生成 `wt=new`）；
  - **复用已有活跃工作区**：下拉选择来自 `GET /api/worktrees?view=picker&status=active` 的活跃列表；区分 4 种状态：`404`（旧版 Viewer 不支持）、离线不可达、空列表、以及上次所选项已失效（保留该项显示并置灰禁用，防止误切）。
  - 刷新按钮自带请求去重与单调序号（丢弃乱序过期响应），恢复后按 `worktree_id` 重新校验。

### 1.2 SPA 路由检测、按对话独立记忆与发送关联（解决 P0-2、P1-1）
- **明确对话命名空间**：
  - `/app/<conv_id>` → `conv:app:<conv_id>`
  - `/gem/<gem_id>/<conv_id>` → `conv:gem:<gem_id>:<conv_id>`
  - 尚无 `<conv_id>` 的空白新对话 → 文档内草稿键 `draft:<documentDraftNonce>`（不跨标签页共享）。
- **可靠的 SPA 导航监听**：
  - `manifest.json` 升至 `1.0.17` 并声明 `"webNavigation"` 权限；由 `background.js` 监听顶层帧（`frameId === 0`）的 `chrome.webNavigation.onHistoryStateUpdated` 并推送给对应标签页的 `content.js`；同时在 `visibilitychange`、`focus` 与点击发送前复核当前 `location.pathname` 与单调递增的 `navSeq`。
- **串行化后台存储与并发版本控制**：
  - 所有对 `chrome.storage.local["wccConvWorktrees"]` 的读改写、版本号比对（CAS）与 **LRU(200)** 淘汰，统一由 `background.js` 内的异步串行队列执行，提交落盘后再应答 `content.js`；同一对话的旧版本号更新不得覆盖新绑定。
  - 若历史对话已被 LRU 淘汰或存储读取失败，面板显式提示**“绑定未恢复”**，在用户显式重选目标前禁止发送隔离指令。
- **新对话防错绑协议（P0-2）**：
  - 发送时冻结上下文快照 `{ tabId, documentId, draftNonce, navSeq, req, wtSpec }`。
  - **绝不**仅凭 `btn.click()` 后的 URL 变化迁移草稿绑定；仅当目标对话（同一 `tabId`/`documentId`）的 DOM 中确认出现包含该精确 `req` 的已发送用户消息后，才将 `draft:<draftNonce>` 迁移落盘至 `conv:<ns>:<conv_id>`。
  - 从 `wtAction='new'` 自动切换为 `wtAction='reuse'`（绑定具体 `worktree_id`）必须额外通过 `background.js` 查询 `GET /api/worktrees?view=picker&req=<req>` 取得本地权威创建回执。
  - 若期间用户切走导致无法关联，保留待绑定状态（`pending_bind`），由用户手动选择。
  - 发送失败回滚回调仅在当前 `(navSeq, draftNonce)` 未变化且编辑器内容仍等于本次注入文本时才执行恢复。

### 1.3 路由胶囊语法与确定性本地入口（解决 P0-1）
- 首行完整匹配（允许前置现有 `@Desktop Commander Remote Mcp @DevSpace` 等 MCP 行）；未开启隔离时胶囊格式与旧版完全一致。
- 开启隔离时：
  - 使用保留请求前缀：`req=wcc_wt_<ts36>_<rand>`；
  - 追加唯一 `wt` 字段：仅接受 `wt=new`、`wt=new:<slug>`（`[A-Za-z0-9_-]{1,32}`）或 `wt=wt_[0-9a-f]{32}`；拒绝重复 `wt`、空值、跨行或超长值。
- **Web 与桌面 Skill 共用确定性入口 `commander_cli.py worktree-route`**：
  - 接收 `--directive-header <raw_line>`、`--repo <dir>`（对照授权仓库根目录校验）及可选 `--caller-scope`；
  - 解析 `wt`、`channel`、`req`：`channel=auto` 按仓库/目标 worktree 的原生归属通道解析；`manual_mcp` 与 `wt` 同时出现直接返回 `error.code="incompatible_channel_for_worktree"`（exit 2）；
  - 若 `wt=new[:<slug>]`，按 `(caller_scope, request_id)` 幂等创建或复用同一 worktree，输出规范化 `worktree_id`、`worktree_path`、`owner_channel` 供后续 `exec-launch --worktree-id` 使用（同一需求拆多轮时可继续复用同一 `worktree_id`，各阶段使用独立阶段 `req`）。
- **CLI 防降级门禁**：`exec-launch` 收到 `wcc_wt_` 前缀的 `--request-id` 但未提供合法已核验的 `--worktree-id` 时，一律拒绝启动（`error.code="worktree_required_for_wt_request"`，exit 2），彻底阻断旧 Skill 降级写入原目录。
- **发布门槛**：同步更新仓库内 `skill_draft_v2.md` 及云端/桌面 Skill，并在上线前以真实 Gem 走 `worktree-route -> exec-launch --worktree-id` 完成端到端验收。

---

## 二、底层 CLI、SQLite 侧表与双通道引擎（`commander_cli.py`）

### 2.1 向后兼容的 SQLite 侧表与幂等迁移（解决 P1-4）
- **严禁直接 `ALTER TABLE` 改动 `runs` 或 `queued_launches` 现有列结构**（避免破坏混跑旧进程中无列名的 `INSERT ... VALUES` 语句）。
- 新增版本化迁移表 `schema_migrations(version INTEGER PRIMARY KEY, applied_ts REAL NOT NULL)`，以短事务幂等创建 4 张侧表：
  1. `worktrees`：
     - `worktree_id TEXT PRIMARY KEY`（不透明随机 ID：`wt_<32hex>`，彻底消除 slug/时间戳冲突）
     - `repo_key TEXT NOT NULL`（基于原生环境真实 `git_common_dir` 的规范哈希/规范路径）
     - `repo_root TEXT NOT NULL`、`base_checkout_key TEXT NOT NULL`
     - `owner_channel TEXT NOT NULL`（`win` | `wsl`）、`wsl_distro TEXT`
     - `worktree_path TEXT NOT NULL UNIQUE`（受管根下的规范绝对路径）
     - `git_common_dir TEXT NOT NULL`、`git_admin_dir TEXT NOT NULL`（`.git/worktrees/<name>` 规范路径）
     - `creation_generation TEXT NOT NULL`（UUID 代次标识）
     - `slug TEXT`、`base_branch_ref TEXT NOT NULL`（完整 `refs/heads/...`）、`branch_ref TEXT NOT NULL`（完整 `refs/heads/wcc/...`）
     - `base_oid TEXT NOT NULL`、`merged_source_oid TEXT`、`merged_result_oid TEXT`
     - `status TEXT NOT NULL`（`active` | `merged` | `removed` | `stale` | `orphaned`）
     - `caller_scope TEXT`、`create_request_id TEXT`（唯一约束 `(caller_scope, create_request_id)` 实现创建幂等）
     - `revision INTEGER NOT NULL DEFAULT 1`、`created_ts REAL NOT NULL`、`updated_ts REAL NOT NULL`
     - 唯一约束 `UNIQUE(repo_key, branch_ref)`（仅对非 `removed` 状态或通过部分唯一索引 `WHERE status != 'removed'`），列表索引 `INDEX(repo_key, status, updated_ts)`。
  2. `worktree_operations`：
     - `operation_id TEXT PRIMARY KEY`、`worktree_id TEXT NOT NULL`、`repo_key TEXT NOT NULL`
     - `op_kind TEXT NOT NULL`（`create` | `merge` | `remove`）、`request_hash TEXT NOT NULL`
     - `target_generation TEXT NOT NULL`、`expected_revision INTEGER`、`expected_base_oid TEXT`、`expected_source_oid TEXT`
     - `phase TEXT NOT NULL`（`running` | `succeeded` | `failed` | `needs_recovery`）
     - `owner_pid INTEGER`、`owner_ctime INTEGER`、`result_json TEXT`、`created_ts REAL NOT NULL`、`updated_ts REAL NOT NULL`
  3. `worktree_runs`：`run_id TEXT PRIMARY KEY`、`worktree_id TEXT NOT NULL`、`creation_generation TEXT NOT NULL`、`worktree_path TEXT NOT NULL`、`created_ts REAL NOT NULL`
  4. `worktree_queue`：`queue_id TEXT PRIMARY KEY`、`worktree_id TEXT NOT NULL`、`creation_generation TEXT NOT NULL`、`worktree_path TEXT NOT NULL`、`created_ts REAL NOT NULL`
- 旧库首次运行只读 `worktree-list` 时，若尚未迁移则返回 `{"initialized": false, "items": []}` 而非报错。
- 队列与哈希兼容：
  - 未传 `--worktree-id` 时，v4 请求哈希计算保持 100% 原字段不变（确保 `tests/test_hardening_v4.py:89` 零变动）；
  - 传入 `--worktree-id` 时，将 `(worktree_id, creation_generation, worktree_path)` 纳入请求哈希、`worktree_queue` 与回执；同请求重放直接返回既有回执，新请求与队首认领均重新校验身份与 `active` 状态。

### 2.2 双通道归属判定、受管根目录与边界拒绝规则（解决 P1-2、P1-3）
- **原生运行时归属**：
  - Windows 卷路径（`D:\...`）及其 `/mnt/<drive>/...` 别名统一归属 `owner_channel='win'`，使用 Windows 原生 `git.exe` 解析真实 `top_level`、`git_common_dir`、`git_dir`，受管根目录为 `D:\CodexTasks\worktrees\<repo_slug>_<repo_hash8>\<worktree_id>`；
  - WSL2 原生 Linux 路径（`/home/...` 等）统一归属 `owner_channel='wsl'` + 固定 `wsl_distro`，使用该 distro 内的原生 `git` 解析，受管根目录为 `/home/wjc/.codex-worktrees/<repo_slug>_<repo_hash8>/<worktree_id>`。
  - `exec-launch --worktree-id` 若传入的 `--channel` 与 `owner_channel` 不一致，直接拒绝（`error.code="channel_mismatch"`，exit 2）。
  - 所有路径组件经真实路径解析（realpath）后必须严格落在受管根目录之下，禁止通过 Windows junction 或 WSL symlink 越界逃逸；同名 clone 通过 `repo_hash8`（`git_common_dir` 摘要）天然分桶；分支创建前校验 `git show-ref --verify --quiet refs/heads/<branch>` 防止冲突；换行符沿用仓库原生属性，不修改全局或共享 `core.autocrlf`。
- **明确的仓库边界拒绝条件（P1-3）**：
  - 非 Git 目录 → `not_a_git_repo`（exit 2）；
  - bare 仓库 → `bare_repo_unsupported`（exit 2）；
  - 无提交的 unborn 分支 → `unborn_branch_unsupported`（exit 2）；
  - detached HEAD 且未显式传 `--base <branch>` → `detached_head_requires_base`（exit 2）；默认基准必须解析到存在的本地分支和提交；
  - 涉及 gitlink（mode `160000` 子模块）的创建、合并或清理 → `submodule_unsupported`（exit 2，v4.6 初版不自动初始化子模块）；
  - 浅克隆：允许基于本地已有对象创建，但合并与安全删除必须取得本地祖先证明，否则返回 `shallow_history_insufficient`（exit 2）；
  - 脏原目录创建：允许并显式返回 `source_repo_dirty: true` 告警，绝不静默拷贝未提交改动。

### 2.3 统一占用协议、受管进程树回收与身份核验（解决 P0-3、P0-4）
- **单事务占用检查与操作登记**：
  - `worktree-merge` 与 `worktree-remove` 在同一个 SQLite `BEGIN IMMEDIATE` 事务内原子检查：目标 worktree（合并时还含基准 checkout）在 `worktree_runs`、`worktree_queue`、`workspace_locks`、`worktree_operations` 以及 `pipeline_runner.py` 活跃可写阶段中占用数为 0，并立即写入 `worktree_operations(phase='running')` 与仓库级生命周期锁（按规范 `git_common_dir` 键）；
  - `exec-launch`（**覆盖所有任务模式，含 `review`/`readonly`/`build`**）、`queued_launches` 队首认领、worker 启动前门禁以及 `pipeline_runner.py` 可写阶段，均在 `BEGIN IMMEDIATE` 内检查 `worktree_operations` 冲突后才可认领/启动；
  - Git 子进程在 SQLite 事务外执行，生命周期锁持续到后验状态核验完成并落账为止；同一 checkout 键串行排队（FIFO），同仓库不同 worktree 真并发执行。
- **身份与创建代次复核（P0-4）**：
  - 每次 `exec-launch --worktree-id`、合并或清理前，都在原生 Git 中重新核对 `worktree_path` 的真实 `git_common_dir` 与 `git_admin_dir` 是否与登记一致；一旦目录被手工替换或不一致，标记为 `orphaned` 并阻断操作（`--force` 亦不可绕过）。
- **全路径受管进程树退出核验（P0-4）**：
  - **Windows**：将 worker 及其派生子进程纳入受管 Windows Job Object；无论正常退出（exit 0）还是超时/取消，释放占用前必须核验 Job Object 活跃进程数为 0（必要时终止残留后代并确认归零）；
  - **WSL2**：worker 在独立会话/进程组（`setsid`）下运行；正常退出与取消路径均验证整个受管进程组已完全退出，无法证实进程树清空时保持 `cleanup_state='failed'` 并持续阻断 worktree 释放；
  - 操作意图在调用 Git 前持久化至 `worktree_operations`，进程崩溃重启后凭登记与实时 Git 证据对账恢复，绝不盲目解锁。

### 2.4 无污染合并、准确清理与执行层防 Push 护栏（解决 P0-5、P0-6、P0-7）
- **合并协议（`worktree-merge --worktree-id <id> [--mode ff-only|merge|squash] --operation-id <op> --expected-revision <rev>`，默认 `ff-only`）**：
  1. 冻结基准 `base_oid` 与源 `source_oid`；拒绝存在未完成 `MERGE_HEAD`/`REBASE_HEAD`/`CHERRY_PICK_HEAD`/`BISECT_LOG` 的仓库；校验基准 checkout 处于 `base_branch_ref` 且 staged/unstaged/untracked 全部干净；校验源 worktree 工作树干净且相对基准有新增提交。
  2. **临时暂存 checkout 构造与核验（解决 P0-5）**：
     - `ff-only`：核验 `git merge-base --is-ancestor <base_oid> <source_oid>`，令 `result_oid = source_oid`；
     - `merge` / `squash`：在受管根下创建本操作独占的临时 detached worktree `<managed_root>/.merge-staging/<operation_id>`（检出 `base_oid`）；`merge` 执行 `git merge --no-ff --no-edit <source_oid>` 并核验新提交具有双亲 `(base_oid, source_oid)`；`squash` 执行 `git merge --squash <source_oid>` + `git commit -m "wcc: squash <worktree_id> (<branch_ref>)"` 并核验新提交具有单亲 `base_oid`。冲突时仅清理该临时 checkout 并返回 `merge_conflict`（exit 2），真实基准目录零污染。
  3. **真实基准落地与后验核验**：重新核验真实基准目录仍位于 `base_oid` 且干净，执行 `git merge --ff-only --no-overwrite-ignore <result_oid>`（保护被忽略文件不被覆盖）；后验核查 `HEAD == result_oid`、索引/工作树干净且无 `MERGE_HEAD`，方才更新 `status='merged'`、`merged_source_oid=source_oid`、`merged_result_oid=result_oid`、`revision += 1` 并清理临时 checkout。落地超时或状态不明时标记 `needs_recovery`、保留锁、返回 exit 1。
- **清理协议（`worktree-remove --worktree-id <id> [--delete-branch] [--force] --operation-id <op> --expected-revision <rev>`，解决 P0-6）**：
  - 不信任历史 `status='merged'`，始终以实时 `current_source_oid` 核验已合入关系：仅当 `git merge-base --is-ancestor <current_source_oid> <base_branch_ref>` 成立，或（`current_source_oid == merged_source_oid` 且 `merged_result_oid` 可从 `base_branch_ref` 到达）时才视为已合入；合并后又新增提交将被拦截。
  - 同步检查 staged/unstaged/untracked/ignored 文件与 Git worktree `locked` 状态；`--force` 仅放宽已确认归属且已确认无占用目标的脏文件/未合并检查，绝不绕过活跃占用或身份不符。
  - `--delete-branch` 独立验证该精确 `branch_ref` 最新提交已保留（或合法 `--force`）且未被任何 checkout 检出。
  - **严禁调用全局 `git worktree prune`**；仅执行定向 `git worktree remove [--force] <worktree_path>`，并在后验确认磁盘目录与 `git worktree list --porcelain` 中该精确 `git_admin_dir` 均已消失后，才标记 `status='removed'`、`revision += 1`。
- **执行层防 Push 与 Git Hook/驱动封锁（解决 P0-7）**：
  - **生命周期 Git 包装器**：所有由 `commander_cli.py` 执行的 Git 命令均清理继承的 `GIT_DIR`/`GIT_WORK_TREE`/`GIT_INDEX_FILE`/`GIT_COMMON_DIR`/`GIT_CONFIG_*`/`GIT_SSH_COMMAND`/`GIT_ASKPASS`，强制注入 `-c core.hooksPath=<empty_readonly_dir>`、`-c diff.external=`、`-c diff.textconv=`、`-c core.fsmonitor=false`、`-c protocol.allow=never`，并拒绝配置了未受控 smudge/clean filter 或 `extensions.partialClone` 的仓库执行生命周期操作。
  - **隔离 Worker 子进程防 Push 隔离层**：`exec-launch --worktree-id` 启动 Codex worker 子进程时，通过只影响子进程环境的 `GIT_CONFIG_COUNT`/`GIT_CONFIG_KEY_*`/`GIT_CONFIG_VALUE_*`（不修改仓库 `.git/config`）将所有已配置 remote 的 `remote.<name>.pushurl` 及常见协议前缀（`git@`、`https://`、`http://`、`ssh://`、`file://`）的 `pushInsteadOf` 重写为不可达占位符 `wcc-no-push-disabled://`，并设置 `GIT_TERMINAL_PROMPT=0` 与 `GIT_SSH_COMMAND=false`；从而在不影响模型 API 通信的前提下，从执行层拦截隔离工作区子进程的意外 `git push`（同时保留提示词红线作为第二道防线）。
- **CLI 输出与退出码契约**：stdout 严格输出单个 JSON 对象；退出码 `0` = 成功/已受理/幂等回放，`2` = 参数错误/门禁拒绝/已验证回滚的合并冲突，`1` = 基础设施故障或 `needs_recovery`；错误统一结构 `{"error": {"code": "...", "message": "...", "details": {...}}}`。

---

## 三、审计面板 API、严格 CSP 与安全交互（`runs_viewer.py`）

### 3.1 分路由鉴权与 CORS 最小化（解决 P1-5、P1-6）
- 扩展侧所有请求一律经 `background.js` 发起（先校验 `sender.id === chrome.runtime.id`、顶层 Gemini 源、`frameId === 0`），`content.js` 不直连 `127.0.0.1`。
- **`GET /api/worktrees`**：
  - 强制校验 canonical `Host == 127.0.0.1:<server.server_port>`；支持分页（`limit` 默认 50 上限 200、`offset`），按仓库合并 Git 探测并限制并发（semaphore ≤ 4），只读 Git 调用加 `--no-optional-locks` 与 5s 超时（超时返回 `verification: "unknown"`, `dirty_files: null`, `observed_ts`，绝不误判已删除或无占用）。
  - `view=picker`（默认，仅 `status=active`，可选精确 `req=<req>` 查询本人创建回执）：仅返回最小选择字段（`worktree_id`、`repo_name`、`branch_name`、`slug`、`status`、`ahead_commits`、`dirty_files`、`active_run_count`、`revision`、`observed_ts`），不含绝对路径与完整 run ID；仅对明确配置的扩展 ID（`WCC_EXTENSION_ORIGIN` / 固定 `chrome-extension://<id>`）返回 `Access-Control-Allow-Origin` 与 `GET, OPTIONS`（绝不开放 `POST` 或通配符）。
  - `view=full` 或 `status=all`：必须校验 Viewer `X-WCC-Cancel-Token`，不返回 CORS 头。
- **`GET /api/worktree-diff?id=<worktree_id>`**：
  - canonical Host + Viewer token + 无 CORS + 拒绝显式异源 `Origin`；基于冻结的 `(base_oid, head_oid)` 与 10s 超时、流式 128 KiB UTF-8 截断（超限即终止子进程，不整块读入内存）；二进制文件仅返回路径与变更摘要，另附 `uncommitted_file_count` 提示。
- **`POST /api/worktree-merge` 与 `POST /api/worktree-remove`**：
  - 抽取并复用 `post_cancel()` 的统一鉴权函数（按 `server.server_port` 动态生成 canonical Host/Origin，无 CORS，常量时间 `X-WCC-Cancel-Token`，严格 `application/json`，请求体上限 4 KiB）。
  - 必传 `id`、`operation_id`、`expected_revision`（`merge` 可选 `mode`；`remove` 可选布尔 `delete_branch`，**Web 接口仅允许安全清理，`--force` 仅限本地 CLI**）。
  - 幂等与异步：`operation_id` + 相同请求体返回同一回执，内容不同或 `expected_revision` 过期返回 `409`；同步等待超时（15s）返回 `202 Accepted` + `operation_id`，由同源鉴权接口 `GET /api/worktree-ops?operation_id=<id>` 轮询最终核验结果。错误码完整覆盖 `400/403/404/409/413/415/503/504`。

### 3.2 外部化静态资源、严格 CSP 与审计视图（解决 P1-7、P2-2）
- 将 `runs_viewer.py` 共用 HTML 中的内联 `<script>` 与 `<style>` 抽离为同源静态资源 `/static/app.js` 与 `/static/app.css`（`Cache-Control: no-store`）。
- 所有共用 HTML 路由启用严格 CSP：`default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'`；CSRF token 仅在 canonical Host 的 HTML `<meta name="wcc-csrf-token">` 中注入。
- Worktrees 抽屉全部使用 `createElement` + `textContent` 渲染（杜绝 XSS）；合并/清理确认弹窗冻结 `(worktree_id, expected_revision, base_oid, head_oid)`，遇 `409` 提示重新预览。
- 审计列表在 run 与 queue 卡片上展示 `worktree_id`、仓库名与实际通道；隔离任务的展示分组按 `(worktree_id, chain_id)` 隔离展示（排队与锁仍按 checkout 键），抽屉支持按 `worktree_id` 深链。

---

## 四、回归兼容与自动化测试验收矩阵（解决 P1-8）

1. **版本与既有测试同步升级**：
   - `chrome-extension/manifest.json` 升至 `1.0.17`（新增 `"webNavigation"`），同步更新 `tests/test_hardening_v3.py` 与 `tests/test_commander_v45_enhancements.py` 中的版本号断言；
   - 更新 `tests/test_commander_v45_enhancements.py` 中的 CSP/脚本断言以验证严格 CSP 指令与外部 `/static/app.js` 加载；
   - `tests/test_hardening_v3.py` 独立通过 `main()` 在临时隔离副本中执行（隔离 SQLite、runs、captures、worktree 根与动态 `127.0.0.1:0` 端口），严禁触碰生产 `ROOT/runs` 与 `18765`。
2. **新增 `tests/test_worktree_v46.py` 与 Node 扩展测试**：
   - **浏览器与路由**：双标签并发写入、同对话版本冲突、LRU 第 201 条淘汰、“绑定未恢复”阻断、`/app` 与 `/gem` 首发、首发后切走防错绑、乱序响应丢弃、旧接收端传 `wcc_wt_` 无 `--worktree-id` 被硬拒绝、`manual_mcp` + `wt` 硬拒绝。
   - **迁移、双通道与并发**：从 v4/v4.5 旧库并发迁移、无 `--worktree-id` 哈希完全不变、Win 临时仓库 + WSL 原生临时仓库 + `/mnt/d` 别名、同仓库双 worktree 真并发、同 worktree FIFO、清理与直接派单/队首认领竞态、受管进程树仍有活跃子进程时阻断释放。
   - **Git 边界、合并、清理与防 Push**：非 Git / bare / detached / unborn / 浅克隆 / 子模块 / 脏原目录 / 同名 clone / 目录身份替换；`ff-only` / `merge` / `squash` 成功与冲突（基准目录零污染、忽略文件保留）；合并后新增提交拦截、`--force` 仍受占用与身份保护、禁用全局 `prune`、崩溃后 `needs_recovery` 对账；本地 bare remote 夹具实测隔离 worker 执行 `git push` 被执行层拦截。
   - **HTTP 与页面**：全部使用 `127.0.0.1:0`，验证非法 Host/Origin/token/JSON/ID、CORS 最小化与无 `POST`、无 token 拒绝 diff/full、`409` 过期预览、`202` 异步查询、128 KiB 流式截断、二进制摘要、Git 探测超时返回 `verification=unknown`、CSP 与 XSS 转义。
