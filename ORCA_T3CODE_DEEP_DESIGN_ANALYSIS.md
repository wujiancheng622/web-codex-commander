# Orca 与 T3 Code 深度源码分析及借鉴改造蓝图

> **编写日期**：2026-12-08  
> **分析目的**：基于对 `pingdotgg/t3code` 与 `stablyai/orca` 核心编排源码的逐模块拆解，提炼高价值、经实战验证的工程设计，形成面向 **`web-codex-commander`（网页端指挥本地 Codex 插件与 CLI）** 及 **网页端自动化量化研发流水线** 的吸收改造蓝图，供后续提交 Codex 审稿与分阶段编码落地。

---

## 一、两项目真实规模与源码核查范围说明

| 项目 | GitHub 仓库 | 规模（2026-12 实测） | 核心定位 | 本次重点精读的源码模块 |
| :--- | :--- | :--- | :--- | :--- |
| **T3 Code** | `pingdotgg/t3code` | 92.9k stars / ~1.49 GB / `orchestration-v2` 197 文件 + `workflows` 21 文件 | 事件溯源多 Agent 控制面（Web/Desktop/Mobile + MCP 编排 + 持久化流水线） | `docs/internals/01_architecture.md`、`docs/user/workflows.md`、`docs/user/portable-handoffs.md`、`docs/user/subagents.md`、`packages/provider-core/src/server/orchestrationInstructions.ts`、`apps/server/src/mcp/toolkits/orchestrator/tools.ts`、`apps/server/src/orchestration-v2/{CommandReceiptStore,DispatchModeLimit,CheckpointRestoreSafety,ContextHandoffService,EffectWorker}.ts`、`apps/server/src/workflows/{WorkflowEngine,WorkflowAgents}.ts` |
| **Orca** | `stablyai/orca` | 165.1k stars / ~4.57 GB / `runtime/orchestration` 100+ 文件 | 多 Agent 并发开发工作台（Worktree 隔离 + 邮箱/任务总线 + 决策门 + 进程生命周期治理） | `orca.dev/docs/cli/orchestration`、`skill-guides/orchestration/references/{worker-teardown,recovery-and-cleanup,coordinator-loop,messaging-and-gates}.md`、`src/main/runtime/orchestration/coordinator/{coordinator,coordinator-dag-convergence}.ts`、`src/main/runtime/orchestration/db/{lifecycle-transition,attempt-outcome-projection,decision-gates/decision-gate-store,mutation-receipts/mutation-receipt-store}.ts` |

> **说明**：两个仓库体量合计超 6 GB（包含 Electron 桌面壳、iOS/Android 原生端、音频/UI/多平台打包与测试固件）。本次分析聚焦于与我们直接相关的**核心编排引擎、状态机、幂等回执、权限边界、Worktree/快照隔离、上下文交接与持久化流水线**源码，共精读 20 余份核心 TypeScript 源文件与官方内部规范文档。

---

## 二、逐模块深度源码拆解：哪些设计真正高明且值得吸收？

### 模块 1：强幂等回执与“意图/执行解耦”（T3 Code `CommandReceiptStore.ts` + Orca `mutation-receipt-store.ts`）
- **源码实现细节**：
  - Orca 在 `beginMutationReceipt()` 中以 `(caller_fingerprint, request_id)` 为主键写入 SQLite，并**强制校验 `method` 与 `payload_hash`**。若同一 `request_id` 携带了不同参数（`payload_hash` 不一致），立即抛出 `request_mismatch` 拒绝执行；一致时按回执状态返回 `started` / `pending` / `completed`。
  - T3 Code 在 `01_architecture.md` 与 `EffectWorker.ts` 中坚持“**命令确认 ≠ 执行完成**”：先在数据库事务内原子落盘意图与回执，再由后台 Effect Worker 异步执行外部 I/O；若进程重启后发现原 Worker 已失联，相关副作用标记作废而不盲目重放。
- **对比我们现状的短板**：
  - `commander_cli.py` v3.2 刚加上 `--request-id` 去重，但仅检查 `request_id` 字符串匹配，**未校验 `payload_hash`**（若误复用同一 ID 发了不同 prompt，会静默返回旧运行结果）。
- **借鉴改造**：
  - 在 `commander_cli.py` `meta.json` 中记录 `payload_hash = sha256(channel + cwd + model + effort + prompt_text)`；重复 `--request-id` 命中时，若 `payload_hash` 一致则幂等返回旧运行，不一致则明确报错 `request_mismatch`（退出码 `2`）。

---

### 模块 2：严格的三层生命周期与观测新鲜度（Orca `attempt-outcome-projection.ts` + `lifecycle-transition.ts` + `worker-teardown.md`）
- **源码实现细节**：
  - **三层解耦**：Orca 严格区分 `settled`（业务出结论）、`ended`（会话休眠但可续接）与 `destroyed`（证实 OS 进程已销毁）。
  - **观测新鲜度（Freshness）**：`projectFreshness()` 规定任何 `live` 存活观测超过 `60s`（或时钟漂移超 `5s`）即自动降级为 `unverifiable`；**沉默、超时或无法验活绝不等于进程已死**，此时禁止自动重试拉起第二个并发进程。
  - **区分 `finished_unverified`**：当进程退出但未产出合规报告时，标记为 `finished_unverified`（而非笼统的 `failed`）。
  - **合法状态迁移图（`LEGAL_TRANSITIONS`）**：终态（`completed` / `failed` / `circuit_broken`）不允许被迟到事件复活；状态迁移通过原子事务落盘。
  - **区分 `stopped`（人工叫停）与 `failed`（底层崩溃）**（T3 Code `WorkflowAgents.ts`）：人工主动叫停绝不触发自动重试。
- **对比我们现状的短板**：
  - `commander_cli.py` 已拆分 `cleanup_state`，但 `exec-check` 在进程失联或 `ctime_unreadable` 时尚未设置“防并发双写锁”，且尚未区分“进程正常退出但未生成有效报告（`finished_unverified`）”与“进程崩溃”。
- **借鉴改造**：
  - 为 `exec-check` / `exec-launch` 增加 **`unverifiable` 防重入锁**：当同任务前一次运行处于 `cleanup_state in ("pending", "failed")` 或 `pid_status == "ctime_unreadable"` 时，拒绝自动重试并提示先执行 `exec-cancel` 核验清理；
  - 区分 `finished_unverified`（退出码 0 但缺 `turn.completed` 或报告）与 `cancelled`（人工取消，不计入失败熔断）。

---

### 模块 3：连续故障熔断器与“环境失败 vs 业务不通过”分离（Orca `recovery-and-cleanup.md` + `coordinator.ts`）
- **源码实现细节**：
  - Orca 设定了明确的熔断机制：同一任务重试链上**连续 3 次派单/启动失败**触发 `circuit_broken` 并直接将任务置为 `failed`，强制停止一切自动重试，且禁止绕过熔断器另起新任务；
  - **极其关键的区分**：Worker 自己正常跑完并回报业务失败（例如测试发现 bug、策略指标不达标）**绝不计入熔断计数**，只把“进程崩溃 / 启动超时 / 通道故障”计入熔断。
- **对比我们现状的短板**：
  - 我们目前只有 `gate_eval.py` 的审稿返修轮次上限（2 轮），缺少流水线层的**基础设施连续失败熔断器**。
- **借鉴改造**：
  - 在多阶段流水线状态中维护独立的 `infra_failure_count`（上限 3 次触发 `CIRCUIT_BROKEN`）与 `business_repair_rounds`（上限 2 轮），彻底隔离“机器/网络抽风”和“代码/策略没过门禁”。

---

### 模块 4：持久化多阶段流水线引擎 `Workflows`（T3 Code `WorkflowEngine.ts` + `WorkflowAgents.ts` + Orca `decision-gate-store.ts` / `coordinator-dag-convergence.ts`）
- **源码实现细节**：
  - **步骤级 Checkpoint + 断点续跑**：T3 Code 的 `Workflow` 将复杂研发拆成可持久化的有序步骤（如 `解析 → 编码 → 审稿 → 人工确认 → 回测`），每完成一步即做输出 Schema 校验并持久化快照；服务重启或网络中断后从断点续跑，绝不重复烧前面步骤的 token。
  - **人工决策卡点（`ask` / `Decision Gate`）防冲突与防死锁**：
    - Orca 的 `createGate()` **禁止在仍有活跃 Worker 运行的任务上强行开启决策门**（必须先停/结算 Worker），防止“一边等人拍板、一边 Codex 还在改文件”；
    - Orca 的 `evaluateDagConvergence()` 在每次轮询自动检测 **`active == 0 && blocked > 0`**（无活跃任务但有阻塞门）的死锁态，立刻上报待人工拍板项而非无限空转。
  - **精准回合中断与静默期**：T3 Code 的 `interrupt({ threadId, turnId })` 携带 `turnId` 防止误杀新回合；清理失败支持指数退避重试（5m / 20m / 80m / 5h）。
- **借鉴改造（核心价值——直接支撑网页端自动化跑流水线）**：
  - 在 `D:\CodexTasks\web-codex-commander\` 新增轻量级、零常驻进程的 **`pipeline_runner.py`**（SQLite 或原子 JSON 状态机），支持声明式多阶段流水线（例如量化研报/工程研发的 `stage_1_prepare → stage_2_codex_exec → stage_3_gate_eval → stage_4_human_ask → stage_5_sandbox_verify`）：
    - 每阶段绑定输入/输出路径与 SHA-256 哈希；
    - 支持 `--pipeline-key` 幂等与 `--resume` 断点续跑；
    - 内置 `WAITING_HUMAN`（人工卡点，仅当当前阶段无活跃进程时允许挂起）与 `CIRCUIT_BROKEN` 状态；
    - 网页端 Gemini 通过单条命令即可推进下一步或读取结构化进度，无需把长状态塞在网页聊天上下文里。

---

### 模块 5：审稿/施工会话分流 + 叶子上下文瘦身 + 4KB 分段硬限（T3 Code `orchestrationInstructions.ts` + `ContextHandoffService.ts` + `Discussion #21783`）
- **源码实现细节**：
  - **审稿强制开新会话**：`orchestrationInstructions.ts` 明确规定——每次复审/二审必须是全新的子任务（只喂精简需求 + 上轮发现 + 本轮修改说明），**禁止往原审稿线程继续发消息**，彻底避免审稿模型被上一轮上下文偏见锚定；小毛病由主控自己修，不再派单。
  - **施工允许续接会话**：长链路排查/连续修改代码支持 `resume` 复用原会话，避免重复读仓浪费额度。
  - **Codex 4,000 字节防截断硬限 & 叶子任务瘦身**：源码明确提示 Codex 会截断超过 4KB 的单段指令；实测显示不向干活的叶子 Worker 注入外层编排指令可节省 26%+ token 并提高专注度。
  - **预算制上下文交接（`Portable Handoffs`）**：跨模型交接按预算（默认 16k token）优先保留原始需求、最近几轮与真实命令输出，**绝不裁剪当前新指令**。
- **借鉴改造**：
  - 给 `commander_cli.py exec-launch` 增加可选 `--resume-session <session_id>`（仅用于施工/长排查续接，审稿模式禁止复用）；
  - 在 `commander_cli.py` 与双端 Skill 中加入 **Prompt 质量守卫**：提示/检查每个分节 `< 4,000` 字节，严禁把外层编排规则塞进下发给 Codex 的 `prompt.txt`。

---

### 模块 6：Worktree 隔离 + 回滚前安全守卫 + 权限天花板（T3 Code `CheckpointRestoreSafety.ts` + `DispatchModeLimit.ts`）
- **源码实现细节**：
  - **按需 Worktree 隔离**：并发改代码时用独立 Git Worktree 分支，不污染主工作区；
  - **回滚前隔离性检查（`isCheckpointRestoreIsolated`）**：执行文件回滚前强制确认该目录没有被其他活跃线程/子 Agent 共享修改，避免一脚回滚抹掉别的任务成果；
  - **隐藏 Git Refs 快照**：不拷贝整个目录，用 Git 隐藏引用保存每轮前后快照，零拷贝对比 Diff 与回滚；
  - **权限天花板（`DispatchModeLimit`）**：子任务权限不得超过父任务或全局上限，且在落盘锁内再次复检（允许降权，禁止提权）。
- **借鉴改造**：
  - 给 `commander_cli.py exec-launch` 增加可选 `--worktree`（在 Git 仓库下自动切独立临时 worktree 运行 Codex，完成后输出 `diff_summary` 与分支名，不自动 merge/push）；
  - 增加轻量 `snapshot` / `diff` 辅助能力，仅在独占 worktree 或无并发活跃任务时允许回滚。

---

## 三、明确“不照搬”的部分（防止过度工程化）

1. **不照搬常驻后台 Daemon / Electron 桌面端 / 移动端中继**：我们寄生在 Gemini 网页端 + Antigravity 桌面端，保持 `commander_cli.py` + `gate_eval.py` + `pipeline_runner.py` 的无常驻轻量 CLI 架构，零运维负担。
2. **不照搬 GitHub PR / Linear / Jira 强绑定**：我们的核心场景是本地量化策略研发（`ManualService` + 沙盒回测 + 实证门禁）与本地工程工具维护，不引入多余的外部 Issue/PR 复杂度。
3. **保留我们独有的核心护城河**：Orca 与 T3 Code 均未解决“Codex 反复无脑否决”和“量化 `result_tier` / 交易红线校验”，我们的 **`gate_eval.py` v3 确定性门禁 + `ManualService` 6 工具 + 中文决策脱水简报** 继续作为核心底座保留并增强。

---

## 四、建议的分阶段落地路线（待提交 Codex 审稿确认）

| 阶段 | 范围与核心交付 | 涉及文件 | 验收标准 |
| :--- | :--- | :--- | :--- |
| **Phase 1：CLI 内核加固（高性价比、低风险）** | ① `--request-id` 增加 `payload_hash` 强校验（`request_mismatch` 退出码 `2`）；<br>② `exec-launch` 新增 `--resume-session <session_id>`（施工续聊，审稿禁用）；<br>③ `unverifiable` / 未清理终态防并发重入锁 + `finished_unverified` 状态细分；<br>④ Prompt 单节 `> 4KB` 告警提示。 | `commander_cli.py`（v3.3）、`tests/test_hardening_v3.py` | 回归单测覆盖：同 ID 异参拒收、`unverifiable` 禁重入、施工续聊命令拼接正确、旧有 10 项测试全绿。 |
| **Phase 2：轻量持久化流水线引擎（网页端自动化核心）** | ① 新增 `pipeline_runner.py`：支持多阶段声明、步骤级 Checkpoint 落盘、`--pipeline-key` 幂等、`--resume` 断点续跑；<br>② 内置 `infra_failure_count` 连续 3 次启动失败熔断（`CIRCUIT_BROKEN`）与业务修复轮次分离；<br>③ 支持 `WAITING_HUMAN` 人工卡点（无活跃进程才允许挂起）与 `active==0 && blocked>0` 死锁检测。 | `pipeline_runner.py`（新）、`tests/test_pipeline_runner.py`（新） | 模拟 5 阶段流水线中途断电/失败后 `--resume` 跳过已完成阶段；连续 3 次模拟启动失败触发熔断；业务失败不触发熔断。 |
| **Phase 3：安全隔离与插件展示增强** | ① `commander_cli.py exec-launch` 支持可选 `--worktree` 自动隔离与改后 Diff 汇总（含独占校验，防共享目录误回滚）；<br>② Chrome 扩展 `v1.1.0` 侧边栏可选展示当前流水线阶段提示与快捷续跑指令；<br>③ 同步更新云端 `web-codex-commander` 与本地 `antigravity-codex-commander` 两套 Skill。 | `commander_cli.py`、`chrome-extension/`、双端 `SKILL.md` | Worktree 隔离创建/Diff/清理闭环验证；Chrome 扩展 `node --check` 与实机加载无异常。 |
