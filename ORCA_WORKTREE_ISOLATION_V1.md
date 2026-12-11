# Web Codex Commander 隔离工作区（Git Worktree）功能设计方案 · V1 草案（v4.6）

> **编制日期**：2026-12-10  
> **目标仓库**：`D:\CodexTasks\web-codex-commander`（基于刚落地的 v4.5 底座：`commander_cli.py`、`runs_viewer.py`、`chrome-extension/` 1.0.16）  
> **核心原则**：借鉴 Orca `worker-created-worktrees.ts` 的工作区归属与安全释放契约，为 Codex 指挥台补齐**多对话窗口并行隔离开发（Git Worktree）**能力；默认仍保持“直接修改原目录”零侵入，勾选后按对话独立绑定工作区，能力全部下沉 `commander_cli.py` + `runs_viewer.py` 供网页端扩展与本地 Skill（Win/WSL 双通道）共同复用；**严禁自动 `git push` 或无保护覆盖合并**。

---

## 一、核心交互与路由协议（Chrome 扩展 `chrome-extension/`）

1. **右侧面板新增「工作区模式（Git Worktree）」区块（`content.js`、`styles.css`、`manifest.json` 升至 `1.0.17`）**：
   - 默认模式：`原目录（默认）`（不附带 `wt=`，100% 向后兼容）。
   - 隔离模式：`隔离工作区（Git Worktree）`，支持两种子选：
     - **新建工作区**：可输入简短任务名 `slug`（仅允许字母/数字/连字符/下划线，如 `fix-cb-daily`，留空自动按时间戳生成）；
     - **复用已有活跃工作区**：下拉选择从 `http://127.0.0.1:18765/api/worktrees?status=active` 拉取的活跃工作区（显示 `worktree_id`、仓库名、分支名与改动数），提供轻量刷新按钮；若本地 18765 不可达则安全降级提示。
2. **按 Gemini 对话 ID 独立记忆（防多窗口串台）**：
   - 从 `location.pathname` 提取当前 Gemini 对话键（如 `/app/<conv_id>` -> `conv:<conv_id>`；尚未生成 ID 的新建空白页用内存态默认原目录，发送首条消息并观察到 URL 变化后自动落盘绑定到该对话 ID）。
   - 在 `chrome.storage.local` 维护有界映射 `wccConvWorktrees`（上限 200 条按最近使用淘汰），记录 `{mode: 'direct'|'worktree', wtAction: 'new'|'reuse', slug, worktreeId}`；切回历史对话自动恢复该对话绑定的工作区，且通过 `MutationObserver`/URL 监听在 SPA 切对话时立即刷新面板显示，绝不跨窗口串台。
3. **路由胶囊极简扩展（`buildDirective`）**：
   - 原目录模式不变；隔离模式仅追加 `wt=new:<slug>`（或 `wt=new`）或 `wt=<worktree_id>`，例如：
     `[CODEX_ROUTE_DIRECTIVE model=gpt-6.2-sol effort=high channel=auto deadline=3600 gate=strict wt=new:fix-cb-daily req=wcc_xxx]`。
   - 仅当 `wt=new:...` 首条消息发送且由 Gemini 创建成功并落盘后，用户可在面板下拉列表中切为复用该 `worktree_id`（后续轮次继续在同一隔离工作区迭代，不重复建新目录）。

---

## 二、底层 CLI、SQLite 登记与 Win/WSL 对称契约（`commander_cli.py`）

1. **SQLite 新增 `worktrees` 表（`commander_state.sqlite3`）**：
   ```sql
   CREATE TABLE IF NOT EXISTS worktrees (
     worktree_id TEXT PRIMARY KEY,
     repo_root TEXT NOT NULL,
     repo_key TEXT NOT NULL,
     channel TEXT NOT NULL,
     base_branch TEXT NOT NULL,
     base_commit TEXT NOT NULL,
     branch_name TEXT NOT NULL,
     worktree_path TEXT NOT NULL,
     worktree_workspace_key TEXT NOT NULL,
     status TEXT NOT NULL,          -- active | merged | removed
     merged_commit TEXT,
     created_ts REAL NOT NULL,
     updated_ts REAL NOT NULL
   );
   ```
2. **统一隔离根目录与 Win/WSL 双通道对称**：
   - Windows 仓库（`D:\src\...` 或 `/mnt/d/...`）统一在 `D:\CodexTasks\worktrees\<repo_name>\<worktree_id>` 创建；WSL 原生 Linux 仓库（`/home/...`）统一在 `/home/wjc/.codex-worktrees/<repo_name>/<worktree_id>` 创建，绝不把 worktree 目录塞进原仓库内部。
   - 每个 worktree 的 `worktree_workspace_key` 复用现有 `workspace_key(worktree_path, channel)`，天然与原仓库及其他 worktree 隔离，实现**同仓库多窗口 `build` 100% 真并发且互不撞锁**。
3. **四大标准 CLI 子命令（网页端与本地 Skill 共用）**：
   - **`worktree-create --repo <dir> [--name <slug>] [--base <branch>] [--channel win|wsl]`**：
     - 校验目标为合法 Git 仓库（非 Git 目录返回结构化错误 `not_a_git_repo` exit 2）；
     - 规范化 `slug`（防路径穿越/非法分支名），生成唯一 `worktree_id`（`wt_<YYYYMMDD_HHMMSS>_<slug>`）与分支 `wcc/<slug>_<short_hex>`；
     - 在目标基准分支（默认当前分支 `HEAD`）执行 `git worktree add -b <branch_name> <worktree_path> <base_ref>`；若原仓库存在未提交改动，在回执中显式返回 `source_repo_dirty: true` 与提示，绝不静默拷贝脏文件。
   - **`worktree-list [--repo <dir>] [--status active|all]`**：
     - 实时交叉核对 SQLite 与 `git worktree list --porcelain`，返回每个工作区的 `branch_name`、`base_branch`、`ahead_commits`、`dirty_files`、`active_run_ids`（查 `runs`/`workspace_locks`/`queued_launches` 中绑定该 `worktree_workspace_key` 的在途任务）与 `path_exists`。
   - **`worktree-merge --worktree-id <id> [--mode ff-only|merge|squash]`（四重安全门禁，绝不自动 `git push`）**：
     - 合并前在同一校验序列中强制检查：
       1. **无在途任务与未清理锁**：该 worktree 及原仓库 `repo_key` 下均无 `running`/`starting`/`queued` 任务或 `cleanup_state in ('pending','failed')`（借鉴 Orca `released` 契约）；
       2. **原仓库工作区干净**：`git status --porcelain` 为空，且当前检出分支与 `base_branch` 一致（不一致则拒绝合并并提示）；
       3. **worktree 改动已提交**：worktree 内 `git status --porcelain` 为空且 `ahead_commits > 0`（有未提交文件时拒绝合并，提示先审查并提交）；
       4. **原子防脏合并**：按模式在原仓库执行 `git merge --ff-only` / `--no-ff` / `--squash`；若冲突，立即执行 `git merge --abort`（确保原仓库恢复干净），返回 `merge_conflict` 与冲突文件列表；成功后更新 `status='merged'` 与 `merged_commit`。
   - **`worktree-remove --worktree-id <id> [--delete-branch] [--force]`（防误删保护）**：
     - 若仍有活跃任务/未清理锁占用，一律拒绝（即使 `--force` 也不强杀运行中任务，要求先 `exec-cancel`）；
     - 若存在未提交改动或未合并提交（`status != 'merged'` 且 `ahead_commits > 0`）且未传 `--force`，返回 `worktree_unmerged_or_dirty` 拒绝删除；
     - 安全通过后执行 `git worktree remove` + `git worktree prune`（可选删 `wcc/*` 分支），更新 `status='removed'`。
4. **`exec-launch` 与 Worktree 联动**：
   - `exec-launch` 可选新增 `--worktree-id <id>`（自动解析其 `worktree_path` 作为 `cwd` 并写入 `meta.json` 的 `worktree_id` 字段，不破坏未传该参数时的 v4 回执哈希）。

---

## 三、审计面板工作区视图与安全操作（`runs_viewer.py`）

1. **只读接口（保留插件跨域读取）**：
   - `GET /api/worktrees?status=active|all`：返回活跃/全部 worktree 实时状态（含 `ahead_commits`、`dirty_files`、`active_run_ids`），允许 `chrome-extension://` CORS（不含 CSRF token）。
   - `GET /api/worktree-diff?id=<worktree_id>`：只读返回 `git diff --stat <base_commit>...HEAD` 与受限大小（≤128 KiB）的 diff 预览（同源只读）。
2. **变更操作接口（复用 v4.5 同源 CSRF 护栏）**：
   - `POST /api/worktree-merge` 与 `POST /api/worktree-remove`：严格沿用 `POST /api/cancel` 的全套安全护栏（规范 `Host == 127.0.0.1:18765`、精确 `Origin == http://127.0.0.1:18765`、无 CORS 头、限长 JSON、常量时间 `X-WCC-Cancel-Token`、安全 ID 正则与并发合并），调用 `commander_cli.py worktree-merge` / `worktree-remove` 并返回结构化结果。
3. **审计页新增「工作区」抽屉/切换页**：
   - 展示所有 `wcc/*` 工作区卡片（仓库、分支、领先提交数、脏文件数、关联任务数），提供「查看 Diff」、带二次确认的「合回基准分支」与「清理工作区」按钮；存在活跃任务时自动禁用合并/清理按钮并标明占用的 `run_id`。

---

## 四、验收标准（3 轮评审定稿后由 `gpt-6.2-sol / medium` 施工并全部通过）

1. **Worktree 全生命周期单测（`tests/test_worktree_v46.py`）**：
   - 真实临时 Git 仓库实测 `worktree-create`、`worktree-list`、同仓库双 worktree 真并发 `exec-launch` 不撞锁、非 Git 目录报错、原仓库脏改动告警；
   - 四重合并门禁全测：活跃任务阻断、原仓库脏阻断、worktree 未提交阻断、分支不匹配阻断、合并冲突自动 `git merge --abort` 恢复干净、正常 `ff-only` / `merge` 合并成功且不触发 `git push`；
   - 防误删测试：活跃任务阻断、未合并/脏目录无 `--force` 阻断、合法清理后 `git worktree list` 与磁盘目录清空。
2. **Viewer 安全与接口测试**：
   - `/api/worktrees`、`/api/worktree-diff` 正常返回；`POST /api/worktree-merge` / `worktree-remove` 无/错 token、非法 Origin/Host、非法 ID 全部返回 `403`/`400`；合法同源请求成功执行。
3. **插件与全套回归**：
   - `manifest.json`（`1.0.17`）合法，`node --check` 通过 `background.js`、`content.js`，Node 单元测试验证按对话 ID 独立记忆不串台与胶囊 `wt=` 生成；
   - 现有全套回归零破坏：`test_hardening_v3.py` + `pytest tests/test_hardening_v4.py tests/test_commander_v45_enhancements.py tests/test_worktree_v46.py` 全绿通过。
